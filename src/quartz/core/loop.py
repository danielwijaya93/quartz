"""Core agent loop: `ipython` cells plus the harness-owned `update_todo` tool."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from typing import Any, cast

from quartz.core.background import format_bash_events
from quartz.core.compact import (
    DEFAULT_KEEP_RECENT_TOKENS,
    CompactionReason,
    CompactionResult,
    compact_messages,
    estimate_context_tokens,
)
from quartz.core.events import NO_OBSERVER, TurnObserver
from quartz.core.images import prune_old_images
from quartz.core.loop_model import (
    AbortSignal,
    TurnAborted,
    _abort_marker,
    _completion_to_dict,
    _is_transient_provider_error,
    _retry_delay_seconds,
    _sleep_interruptible,
    _wait_preempt,
)
from quartz.core.loop_model import _call_model as _model_call
from quartz.core.pricing import TurnUsage
from quartz.core.progress import ProgressCheckpointer, announced_to_user
from quartz.core.session import repair_dangling_tool_calls
from quartz.core.todo import (
    TODO_TOOL_NAME,
    TodoItem,
    TodoStore,
    execute_todo_calls,
    format_todo_context,
    normalize_todos,
    todo_items_from_messages,
    tool_calls_include_valid_todo,
)
from quartz.errors import ContextOverflowError
from quartz.kernel.base import CellExecutor, CellResult, Kernel
from quartz.providers.base import LLMProvider
from quartz.providers.types import ChatMessage, ToolCallDict, ToolDef

logger = logging.getLogger(__name__)

__all__ = [
    "TOOLS",
    "AbortSignal",
    "TurnAborted",
    "TurnUsage",
    "_completion_to_dict",
    "_is_transient_provider_error",
    "_retry_delay_seconds",
    "_sleep_interruptible",
    "_wait_preempt",
    "agent_loop",
    "drain_bash_events",
]


TOOLS: list[ToolDef] = [
    {
        "type": "function",
        "function": {
            "name": "ipython",
            "description": (
                "Execute Python code in a fresh stateless CPython process with top-level `await`. "
                "Variables do not persist across calls; batch related steps in one cell."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "Python code to execute in a stateless CPython cell.",
                    }
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": TODO_TOOL_NAME,
            "description": (
                "Pin and update the user-visible task checklist (x/y steps). Only call this "
                "once you have a concrete multi-step plan (3+ steps) and are ready to execute "
                "— e.g. as your FIRST tool call after the user approves a plan, or immediately "
                "in headless runs. Do not use it during open-ended exploration. Pass the FULL "
                "list every time ({text, status} where status is pending|active|completed); "
                "completed steps stick automatically. Pass an empty list to clear."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "todos": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string", "description": "Short step description."},
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "active", "completed"],
                                },
                            },
                            "required": ["text", "status"],
                        },
                    }
                },
                "required": ["todos"],
            },
        },
    }
]


type _MessageList = list[dict[str, Any]]


def drain_bash_events(kernel: CellExecutor, messages: _MessageList) -> str | None:
    """Drain pending kernel events and append any background notice to ``messages``."""
    events = kernel.drain_events()
    notice = format_bash_events(events)
    if notice:
        messages.append({"role": "user", "content": notice})
    return notice


def _drain_steering(
    steering_queue: asyncio.Queue[str] | None,
    messages: _MessageList,
    observer: TurnObserver = NO_OBSERVER,
) -> list[str]:
    """Drain any mid-turn user steering messages and append them to `messages`."""
    if steering_queue is None:
        return []
    injected: list[str] = []
    while True:
        try:
            text = steering_queue.get_nowait().strip()
        except asyncio.QueueEmpty:
            break
        if not text:
            continue
        messages.append({"role": "user", "content": text})
        injected.append(text)
        observer.on_steering(text)
    return injected


def _parse_tool_calls(
    tool_calls: Sequence[ToolCallDict],
) -> tuple[list[tuple[str, str, str | None]], dict[int, str]]:
    """Parse tool calls into `(id, name, payload)` triples plus validation errors."""
    parsed: list[tuple[str, str, str | None]] = []
    errors: dict[int, str] = {}
    for idx, tc in enumerate(tool_calls):
        fn_name = tc["function"]["name"]
        tc_id = tc["id"]
        if fn_name == TODO_TOOL_NAME:
            parsed.append((tc_id, fn_name, tc["function"].get("arguments") or ""))
            continue
        if fn_name != "ipython":
            parsed.append((tc_id, fn_name, None))
            continue
        try:
            args = json.loads(tc["function"]["arguments"] or "{}")
        except json.JSONDecodeError as exc:
            errors[idx] = f"Invalid JSON arguments for ipython: {exc}. Pass a JSON object with a 'code' string."
            parsed.append((tc_id, fn_name, None))
            continue
        if not isinstance(args, dict) or not isinstance(args.get("code", ""), str):
            errors[idx] = "Invalid arguments for ipython: expected a JSON object with a string 'code' field."
            parsed.append((tc_id, fn_name, None))
            continue
        parsed.append((tc_id, fn_name, args.get("code", "")))
    return parsed, errors


async def _execute_ipython_calls(
    kernel: Kernel,
    parsed_calls: list[tuple[str, str, str | None]],
    ipython_indices: list[int],
    tool_calls: Sequence[ToolCallDict],
    assistant_dict: ChatMessage,
    messages: _MessageList,
    *,
    observer: TurnObserver,
    abort_event: asyncio.Event | None,
    todo_results: dict[int, str] | None = None,
    parse_errors: dict[int, str] | None = None,
) -> dict[int, CellResult]:
    results_by_idx: dict[int, CellResult] = {}
    if not ipython_indices:
        return results_by_idx
    for i in ipython_indices:
        tc_id, _, code = parsed_calls[i]
        observer.on_tool_call(tc_id, code or "")
    observer.on_status("Running ipython...")
    try:
        if len(ipython_indices) > 1:
            results = await asyncio.gather(
                *(kernel.exec_cell(parsed_calls[i][2] or "") for i in ipython_indices)
            )
            for i, cell_res in zip(ipython_indices, results, strict=True):
                results_by_idx[i] = cell_res
        else:
            i = ipython_indices[0]
            results_by_idx[i] = await kernel.exec_cell(parsed_calls[i][2] or "")
    except (KeyboardInterrupt, TurnAborted, asyncio.CancelledError) as exc:
        observer.on_status(None)
        kernel.interrupt()
        marker = _abort_marker(exc, abort_event)
        for idx, rem_tc in enumerate(tool_calls):
            content = (
                todo_results[idx]
                if todo_results is not None and idx in todo_results
                else parse_errors[idx]
                if parse_errors is not None and idx in parse_errors
                else marker
            )
            messages.append({"role": "tool", "tool_call_id": rem_tc["id"], "content": content})
        if isinstance(exc, asyncio.CancelledError) and abort_event is not None and abort_event.is_set():
            raise TurnAborted() from None
        raise
    except Exception:
        if messages and messages[-1] is assistant_dict:
            messages.pop()
        raise
    finally:
        observer.on_status(None)
    return results_by_idx


def _append_tool_results(
    parsed_calls: list[tuple[str, str, str | None]],
    results_by_idx: dict[int, CellResult],
    messages: _MessageList,
    observer: TurnObserver,
    todo_results: dict[int, str] | None = None,
    parse_errors: dict[int, str] | None = None,
) -> None:
    step_images: list[dict[str, str]] = []
    for i, (tc_id, fn_name, _) in enumerate(parsed_calls):
        if fn_name != "ipython" or (parse_errors is not None and i in parse_errors):
            if todo_results is not None and i in todo_results:
                content = todo_results[i]
            elif parse_errors is not None and i in parse_errors:
                content = parse_errors[i]
            else:
                content = f"Unknown tool: {fn_name}. Available tools: ipython, update_todo."
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": content,
                }
            )
            continue
        cell_res = results_by_idx[i]
        if cell_res.images:
            step_images.extend(cell_res.images)
        observer.on_tool_result(tc_id, cell_res)
        messages.append(
            {"role": "tool", "tool_call_id": tc_id, "content": cell_res.format_for_model()}
        )
    if step_images:
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "[tool-images] Attached image(s) from tool output:"},
                    *[
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{img['mime_type']};base64,{img['data']}"},
                        }
                        for img in step_images
                    ],
                ],
            }
        )


async def _compact_and_update(
    client: LLMProvider,
    model: str,
    messages: _MessageList,
    kernel: Kernel,
    *,
    budget: int | None,
    keep_tokens: int,
    system_tokens: int,
    observer: TurnObserver,
) -> tuple[CompactionResult, int | None]:
    result = await compact_messages(
        client, model, messages, kernel, budget_tokens=budget, keep_recent_tokens=keep_tokens
    )
    messages[:] = result.messages
    if result.changed:
        observer.on_compaction(result)
        return result, system_tokens + result.estimated_tokens_after
    return result, None


def _reinject_todo_context(messages: _MessageList, current_todos: list[TodoItem]) -> None:
    """Append the current todo context after compaction so the model keeps its bearings."""
    if current_todos and (todo_context := format_todo_context(current_todos)):
        messages.append({"role": "user", "content": todo_context})


def _seed_todos(
    messages: _MessageList,
    initial_todos: Sequence[TodoItem] | None,
) -> list[TodoItem]:
    if initial_todos is not None:
        try:
            return normalize_todos(list(initial_todos))
        except ValueError:
            return []
    return todo_items_from_messages(messages)


def _handle_progress_refusal(
    progress: ProgressCheckpointer,
    assistant_dict: ChatMessage,
    tool_calls: Sequence[ToolCallDict],
    messages: _MessageList,
    text_content: str,
) -> bool:
    answered = bool(text_content.strip()) or tool_calls_include_valid_todo(tool_calls)
    progress.settle(updated=answered)
    if answered or (refusal := progress.refuse()) is None:
        return False
    if tool_calls:
        messages.append(cast(Any, assistant_dict))
        for tc in tool_calls:
            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": refusal})
    else:
        messages.append({"role": "user", "content": refusal})
    return True


async def _run_tool_step(
    kernel: Kernel,
    tool_calls: Sequence[ToolCallDict],
    assistant_dict: ChatMessage,
    messages: _MessageList,
    progress: ProgressCheckpointer,
    *,
    observer: TurnObserver,
    abort_event: asyncio.Event | None,
    steering_queue: asyncio.Queue[str] | None,
    todo_sink: TodoStore | None = None,
    current_todos: list[TodoItem] | None = None,
) -> None:
    """Execute one assistant tool-call step and append every tool result.

    `update_todo` calls run first — they are harness-owned, already validated
    by the refusal gate, and cheap: settling progress and persisting the list
    before any interpreter work keeps a failing or aborted cell from losing a
    step transition the user has already seen. `ipython` cells follow.
    """
    parsed_calls, parse_errors = _parse_tool_calls(tool_calls)
    todo_indices = [i for i, (_, fn, _) in enumerate(parsed_calls) if fn == TODO_TOOL_NAME]
    ipython_indices = [
        i for i, (_, fn, _) in enumerate(parsed_calls) if fn == "ipython" and i not in parse_errors
    ]
    local_todos: list[TodoItem] = current_todos if current_todos is not None else []
    prev_todos = list(local_todos)
    todo_results, todo_applied = execute_todo_calls(
        parsed_calls,
        todo_indices,
        observer=observer,
        todo_sink=todo_sink,
        current_todos=local_todos,
        progress=progress,
    )
    try:
        results_by_idx = await _execute_ipython_calls(
            kernel, parsed_calls, ipython_indices, tool_calls, assistant_dict, messages,
            observer=observer, abort_event=abort_event,
            todo_results=todo_results, parse_errors=parse_errors,
        )
    except Exception as exc:
        if not isinstance(exc, (KeyboardInterrupt, TurnAborted, asyncio.CancelledError)) and todo_applied:
            local_todos[:] = prev_todos
            if todo_sink is not None:
                todo_sink(prev_todos) if callable(todo_sink) else todo_sink.set_todos(prev_todos)
        raise
    _append_tool_results(parsed_calls, results_by_idx, messages, observer, todo_results, parse_errors)
    progress.record(len(ipython_indices), todo_activity=todo_applied)
    if abort_event is not None and abort_event.is_set():
        raise TurnAborted()
    _drain_steering(steering_queue, messages, observer)


async def agent_loop(
    client: LLMProvider, model: str, system_prompt: str, messages: _MessageList, kernel: Kernel, *,
    observer: TurnObserver = NO_OBSERVER, max_context_tokens: int = 128_000,
    compact_reserve_tokens: int = 16_384, keep_recent_tokens: int = DEFAULT_KEEP_RECENT_TOKENS,
    stream: bool = True, usage_stats: TurnUsage | None = None, initial_prompt_tokens: int = 0,
    effort: str | None = None, abort_event: asyncio.Event | None = None,
    steering_queue: asyncio.Queue[str] | None = None, progress_every: int = 0,
    todo_sink: TodoStore | None = None,
    initial_todos: Sequence[TodoItem] | None = None,
) -> tuple[str, _MessageList, int]:
    """Run the agent loop (`ipython` cells plus harness-owned `update_todo`).

    `todo_sink` persists each validated task list (the runtime passes the
    session); `initial_todos` seeds the in-turn list, defaulting to whatever
    is recoverable from `messages`.
    """
    messages[:] = repair_dangling_tool_calls(messages)
    current_todos = _seed_todos(messages, initial_todos)
    progress = ProgressCheckpointer(progress_every)
    last_prompt_tokens = initial_prompt_tokens
    measured_count = max(0, len(messages) - 1) if initial_prompt_tokens > 0 else 0
    system_tokens = estimate_context_tokens([{"role": "system", "content": system_prompt}])
    compact_threshold = max(4096, max_context_tokens - compact_reserve_tokens)
    overflow_recoveries = 0

    while True:
        if abort_event is not None and abort_event.is_set():
            raise TurnAborted()
        if notice := drain_bash_events(kernel, messages):
            observer.on_bash_notice(notice)
        if last_prompt_tokens + estimate_context_tokens(messages[measured_count:]) >= compact_threshold and len(messages) > 1:
            _, new_tokens = await _compact_and_update(
                client, model, messages, kernel, budget=compact_threshold,
                keep_tokens=keep_recent_tokens, system_tokens=system_tokens, observer=observer,
            )
            if new_tokens is not None:
                last_prompt_tokens, measured_count = new_tokens, len(messages)
                _reinject_todo_context(messages, current_todos)
        if (update_request := progress.take(user_was_told=announced_to_user(messages))) is not None:
            messages.append(update_request)

        full_messages = [{"role": "system", "content": system_prompt}, *prune_old_images(messages)]
        try:
            assistant_dict, usage = await _model_call(
                client, model, full_messages, tools=TOOLS, stream=stream, observer=observer,
                effort=effort, abort_event=abort_event, steering_queue=steering_queue,
            )
        except ContextOverflowError:
            if overflow_recoveries >= 1:
                raise
            overflow_recoveries += 1
            forced, new_tokens = await _compact_and_update(
                client, model, messages, kernel, budget=None,
                keep_tokens=max(4_000, keep_recent_tokens // 2), system_tokens=system_tokens, observer=observer,
            )
            if new_tokens is not None:
                last_prompt_tokens, measured_count = new_tokens, len(messages)
                _reinject_todo_context(messages, current_todos)
            if forced.reason is not CompactionReason.SUMMARIZED:
                raise
            continue

        if usage and usage.input_tokens:
            last_prompt_tokens = int(usage.input_tokens)
        measured_count = len(messages)
        if usage_stats is not None and usage is not None:
            usage_stats.update(usage, model=model)

        tool_calls = assistant_dict.get("tool_calls") or []
        if not tool_calls and assistant_dict.get("content") is None and _drain_steering(steering_queue, messages, observer):
            continue
        raw_content = assistant_dict.get("content")
        text_content = raw_content if isinstance(raw_content, str) else ""
        if _handle_progress_refusal(progress, assistant_dict, tool_calls, messages, text_content):
            continue

        messages.append(cast(Any, assistant_dict))
        if not tool_calls:
            if _drain_steering(steering_queue, messages, observer):
                continue
            return text_content.strip(), messages, last_prompt_tokens

        await _run_tool_step(
            kernel, tool_calls, assistant_dict, messages, progress,
            observer=observer, abort_event=abort_event, steering_queue=steering_queue,
            todo_sink=todo_sink, current_todos=current_todos,
        )
