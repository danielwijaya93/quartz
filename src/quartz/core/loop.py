"""Core agent loop: single-tool `ipython` execution with context compaction."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

from quartz.core.background import format_bash_events
from quartz.core.compact import (
    DEFAULT_KEEP_RECENT_TOKENS,
    CompactionReason,
    CompactionResult,
    StripCache,
    _WireMessages,
    compact_messages,
    estimate_context_tokens,
    prepare_wire_messages,
)
from quartz.core.events import NO_OBSERVER, TurnObserver
from quartz.core.images import MediaAttachment
from quartz.core.meter import meter_message
from quartz.core.pricing import TurnUsage, lookup_pricing
from quartz.core.progress import ProgressCheckpointer, announced_to_user
from quartz.core.session import repair_dangling_tool_calls
from quartz.core.todo import (
    TodoItem,
    TodoStore,
    normalize_todos,
    todo_items_from_messages,
)
from quartz.core.trace import (
    CellTraceEntry,
    extract_error_type,
    extract_helper_calls,
    record_cell_trace,
    truncate_preview,
)
from quartz.errors import (
    AuthenticationError,
    ContextOverflowError,
    ProviderError,
    RateLimitError,
)
from quartz.kernel.base import CellExecutor, CellResult, Kernel
from quartz.kernel.types import DEFAULT_CELL_TIMEOUT_S, MAX_TIMEOUT_S
from quartz.providers.base import (
    CompletionResult,
    LLMProvider,
    ReasoningContentDelta,
    ReasoningDetailsDelta,
    TextDelta,
    ThinkingDelta,
    ToolCallDelta,
    Usage,
    UsageEvent,
    _CompletionAccumulator,
)
from quartz.providers.types import ChatMessage, ToolCallDict, ToolDef

logger = logging.getLogger(__name__)

__all__ = [
    "TOOLS",
    "AbortSignal",
    "TurnAborted",
    "TurnUsage",
    "_completion_to_dict",
    "agent_loop",
    "drain_bash_events",
]


# Tool text stays neutral for both interactive and headless modes so the
# provider prompt cache is never split across modes.
TOOLS: list[ToolDef] = [
    {
        "type": "function",
        "function": {
            "name": "ipython",
            "description": (
                "Execute Python code in a fresh stateless CPython process with top-level `await`. "
                "Variables, `cd`, and env do not persist across calls; batch related steps in one cell. "
                "Default cell timeout is 120 seconds; pass `timeout` (seconds) higher upfront for "
                "known long work (builds, tests, installs). For shell commands prefer blocking `bash(...)` "
                "(supports `cwd`, `timeout`, `env`, and argv list) over `subprocess.run`; for background "
                "jobs use `spawn(...)` and never poll."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "Python code to execute in a stateless CPython cell.",
                    },
                    "timeout": {
                        "type": "number",
                        "description": (
                            "Optional cell execution timeout in seconds (default 120, max 3600). "
                            "Set higher upfront for known long work. On timeout the cell is killed; "
                            "the result says to re-call with a larger timeout or split the work."
                        ),
                    },
                },
                "required": ["code"],
            },
        },
    },
]


# --- Model invocation, streaming accumulation, and transient retry (merged from loop_model.py) ---

_TRANSIENT_HTTP_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_MAX_TRANSIENT_RETRIES = 3
_RETRY_BASE_DELAY_S = 1.0
_MAX_RETRY_AFTER_S = 30.0


class AbortSignal(asyncio.Event):
    """``asyncio.Event`` carrying an optional human-readable abort reason."""

    def __init__(self) -> None:
        super().__init__()
        self.reason: str | None = None

    def trigger(self, reason: str | None = None) -> None:
        if self.reason is None and reason is not None:
            self.reason = reason
        self.set()


def _abort_marker(exc: BaseException, abort_event: asyncio.Event | None) -> str:
    if isinstance(exc, KeyboardInterrupt):
        return "[interrupted by user]"
    reason = abort_event.reason if isinstance(abort_event, AbortSignal) else None
    if reason:
        return f"[aborted: {reason}]"
    return "[aborted by user]"


class TurnAborted(Exception):
    """Raised when an active turn is aborted (user cancel or shutdown)."""


def _completion_to_dict(result: CompletionResult) -> ChatMessage:
    out: ChatMessage = {
        "role": "assistant",
        "content": result.text if result.text else None,
    }
    if result.reasoning_content:
        out["reasoning_content"] = result.reasoning_content
    if result.reasoning_details:
        out["reasoning_details"] = result.reasoning_details
    if result.tool_calls:
        tc_list: list[ToolCallDict] = []
        for tc in result.tool_calls:
            tc_obj: ToolCallDict = {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": tc.arguments},
            }
            if tc.meta.get("thought_signature"):
                tc_obj["thought_signature"] = tc.meta["thought_signature"]
            tc_list.append(tc_obj)
        out["tool_calls"] = tc_list
    return out


class SteeringQueue(asyncio.Queue[str]):
    """``asyncio.Queue[str]`` that exposes an event-driven ``wait_nonempty()``."""

    def __init__(self, maxsize: int = 0) -> None:
        super().__init__(maxsize)
        self._nonempty = asyncio.Event()

    def put_nowait(self, item: str) -> None:
        if not item or not item.strip():
            return
        super().put_nowait(item)
        self._nonempty.set()

    def get_nowait(self) -> str:
        item = super().get_nowait()
        if self.empty():
            self._nonempty.clear()
        return item

    async def wait_nonempty(self) -> None:
        if not self.empty():
            return
        await self._nonempty.wait()


async def _wait_preempt(
    abort_event: asyncio.Event | None,
    steering_queue: asyncio.Queue[str] | None,
) -> str:
    """Wait until either abort_event is set or steering_queue becomes non-empty."""
    if abort_event is not None and abort_event.is_set():
        return "abort"
    if steering_queue is not None and not steering_queue.empty():
        return "steer"
    if abort_event is not None and steering_queue is None:
        await abort_event.wait()
        return "abort"
    wait_fn = getattr(steering_queue, "wait_nonempty", None)
    if callable(wait_fn):
        steer_task: asyncio.Task[Any] = asyncio.create_task(wait_fn())  # type: ignore[arg-type]
        abort_task: asyncio.Task[Any] | None = (
            asyncio.create_task(abort_event.wait()) if abort_event is not None else None
        )
        waiters = {steer_task, abort_task} if abort_task is not None else {steer_task}
        pending: list[asyncio.Task[Any]] = []
        try:
            done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            return "abort" if (abort_task is not None and abort_task in done) else "steer"
        finally:
            for t in waiters:
                if not t.done():
                    t.cancel()
                    pending.append(t)
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
    while True:
        if abort_event is not None and abort_event.is_set():
            return "abort"
        if steering_queue is not None and not steering_queue.empty():
            return "steer"
        await asyncio.sleep(0.05)


def _httpx2_error_types(*names: str) -> tuple[type[BaseException], ...]:
    """Return requested httpx2 exception classes if httpx2 is loaded (avoiding eager import)."""
    mod = sys.modules.get("httpx2")
    if mod is None:
        return ()
    return tuple(t for n in names if isinstance(t := getattr(mod, n, None), type) and issubclass(t, BaseException))


def _is_transient_provider_error(exc: BaseException) -> bool:
    if isinstance(exc, RateLimitError):
        return True
    if isinstance(exc, (AuthenticationError, ContextOverflowError)):
        return False
    transient_transport = (
        ConnectionError,
        TimeoutError,
        *_httpx2_error_types("TransportError", "TimeoutException"),
    )
    if isinstance(exc, ProviderError):
        if exc.status_code in _TRANSIENT_HTTP_STATUSES:
            return True
        if exc.status_code is None and exc.__cause__ is not None:
            return isinstance(exc.__cause__, transient_transport)
        return False
    return isinstance(exc, transient_transport)


def _retry_delay_seconds(exc: BaseException, attempt: int) -> float:
    if isinstance(exc, RateLimitError) and exc.retry_after is not None and exc.retry_after >= 0:
        return min(float(exc.retry_after), _MAX_RETRY_AFTER_S)
    base = min(_RETRY_BASE_DELAY_S * (2**attempt), _MAX_RETRY_AFTER_S)
    return min(base * random.uniform(0.75, 1.25), _MAX_RETRY_AFTER_S)


async def _sleep_interruptible(
    delay: float,
    abort_event: asyncio.Event | None,
    steering_queue: asyncio.Queue[str] | None,
) -> str | None:
    """Sleep up to ``delay`` seconds, waking immediately on abort or steering."""
    if delay <= 0:
        return None
    if abort_event is None and steering_queue is None:
        await asyncio.sleep(delay)
        return None
    sleep_task = asyncio.create_task(asyncio.sleep(delay))
    preempt_task = asyncio.create_task(_wait_preempt(abort_event, steering_queue))
    try:
        done, _ = await asyncio.wait({sleep_task, preempt_task}, return_when=asyncio.FIRST_COMPLETED)
        if preempt_task in done:
            if not sleep_task.done():
                sleep_task.cancel()
            with contextlib.suppress(BaseException):
                await sleep_task
            return preempt_task.result()
        return None
    finally:
        for task in (sleep_task, preempt_task):
            if not task.done():
                task.cancel()
            with contextlib.suppress(BaseException):
                await task


async def _drain_stream_events(
    events: Any,
    *,
    acc: _CompletionAccumulator,
    observer: TurnObserver,
    abort_event: asyncio.Event | None,
    steering_queue: asyncio.Queue[str] | None,
    emitted: list[bool] | None,
) -> tuple[Usage | None, bool]:
    """Drain an async event stream in a single task without per-token Task allocations."""
    usage: Usage | None = None
    status_cleared = False
    async for event in events:
        if abort_event is not None and abort_event.is_set():
            raise TurnAborted()
        if steering_queue is not None and not steering_queue.empty():
            return usage, True
        ev_usage, status_cleared = _apply_stream_event(
            event,
            acc=acc,
            observer=observer,
            emitted=emitted,
            status_cleared=status_cleared,
        )
        if ev_usage is not None:
            usage = ev_usage
    return usage, False


def _apply_stream_event(
    event: Any,
    *,
    acc: _CompletionAccumulator,
    observer: TurnObserver,
    emitted: list[bool] | None,
    status_cleared: bool,
) -> tuple[Usage | None, bool]:
    acc.feed(event)
    if isinstance(event, UsageEvent):
        return event.usage, status_cleared
    if isinstance(event, ThinkingDelta):
        if event.text:
            if emitted is not None:
                emitted[0] = True
            observer.on_thinking_delta(event.text)
        return None, status_cleared
    if isinstance(event, ReasoningContentDelta):
        if event.text and emitted is not None:
            emitted[0] = True
        return None, status_cleared
    if isinstance(event, ReasoningDetailsDelta):
        if event.details and emitted is not None:
            emitted[0] = True
        return None, status_cleared
    if isinstance(event, TextDelta):
        if event.text:
            if emitted is not None:
                emitted[0] = True
            if not status_cleared:
                observer.on_status(None)
                status_cleared = True
            observer.on_text_delta(event.text)
        return None, status_cleared
    if isinstance(event, ToolCallDelta) and emitted is not None:
        emitted[0] = True
    return None, status_cleared


async def _consume_stream_handle(
    stream_handle: Any,
    *,
    acc: _CompletionAccumulator,
    observer: TurnObserver,
    abort_event: asyncio.Event | None,
    steering_queue: asyncio.Queue[str] | None,
    preempt_task: asyncio.Task[str] | None,
    emitted: list[bool] | None,
) -> tuple[Usage | None, bool]:
    async with stream_handle as events:
        if abort_event is not None and abort_event.is_set():
            with contextlib.suppress(Exception):
                await stream_handle.aclose()
            raise TurnAborted()
        if steering_queue is not None and not steering_queue.empty():
            with contextlib.suppress(Exception):
                await stream_handle.aclose()
            return None, True

        if preempt_task is None:
            return await _drain_stream_events(
                events,
                acc=acc,
                observer=observer,
                abort_event=abort_event,
                steering_queue=steering_queue,
                emitted=emitted,
            )

        drain_task = asyncio.create_task(
            _drain_stream_events(
                events,
                acc=acc,
                observer=observer,
                abort_event=abort_event,
                steering_queue=steering_queue,
                emitted=emitted,
            )
        )
        try:
            done, _ = await asyncio.wait({drain_task, preempt_task}, return_when=asyncio.FIRST_COMPLETED)
            if abort_event is not None and abort_event.is_set():
                if not drain_task.done():
                    drain_task.cancel()
                with contextlib.suppress(Exception):
                    await stream_handle.aclose()
                with contextlib.suppress(BaseException):
                    await drain_task
                raise TurnAborted()
            if preempt_task in done and drain_task not in done:
                drain_task.cancel()
                with contextlib.suppress(Exception):
                    await stream_handle.aclose()
                with contextlib.suppress(BaseException):
                    await drain_task
                reason = preempt_task.result()
                if reason == "abort":
                    raise TurnAborted()
                return None, True
            return drain_task.result()
        except BaseException:
            if not drain_task.done():
                drain_task.cancel()
            with contextlib.suppress(BaseException):
                await drain_task
            raise


async def _await_or_preempt[T](
    coro: Any,
    preempt_task: asyncio.Task[str] | None,
    abort_event: asyncio.Event | None,
    *,
    cleanup_handle: bool = False,
) -> tuple[T | None, bool]:
    """Await ``coro``, racing against ``preempt_task`` if provided."""
    if preempt_task is None:
        return await coro, False
    call_task: asyncio.Task[T] = asyncio.create_task(coro)
    try:
        done, _ = await asyncio.wait({call_task, preempt_task}, return_when=asyncio.FIRST_COMPLETED)
        if abort_event is not None and abort_event.is_set():
            if not call_task.done():
                call_task.cancel()
            with contextlib.suppress(BaseException):
                res = await call_task
                aclose_fn = getattr(res, "aclose", None) if cleanup_handle else None
                if callable(aclose_fn):
                    await cast(Any, aclose_fn)()
            raise TurnAborted()
        if preempt_task in done and call_task not in done:
            call_task.cancel()
            with contextlib.suppress(BaseException):
                await call_task
            if preempt_task.result() == "abort":
                raise TurnAborted()
            return None, True
        return call_task.result(), False
    except BaseException:
        if not call_task.done():
            call_task.cancel()
        with contextlib.suppress(BaseException):
            await call_task
        raise


async def _call_model_once(
    client: LLMProvider,
    model: str,
    full_messages: Sequence[Mapping[str, Any]],
    *,
    tools: Sequence[ToolDef],
    stream: bool,
    observer: TurnObserver = NO_OBSERVER,
    effort: str | None = None,
    abort_event: asyncio.Event | None = None,
    steering_queue: asyncio.Queue[str] | None = None,
    emitted: list[bool] | None = None,
) -> tuple[ChatMessage, Usage | None]:
    """Execute a single async provider call (streaming or non-streaming)."""
    if abort_event is not None and abort_event.is_set():
        raise TurnAborted()
    preempt_task: asyncio.Task[str] | None = (
        asyncio.create_task(_wait_preempt(abort_event, steering_queue))
        if (abort_event is not None or steering_queue is not None)
        else None
    )
    if not stream:
        observer.on_status("Thinking...")
        try:
            result, preempted = await _await_or_preempt(
                client.complete(model=model, messages=full_messages, tools=tools, effort=effort),
                preempt_task,
                abort_event,
            )
        except asyncio.CancelledError:
            if abort_event is not None and abort_event.is_set():
                raise TurnAborted() from None
            raise
        finally:
            if preempt_task is not None and not preempt_task.done():
                preempt_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await preempt_task
            observer.on_status(None)
        if preempted or result is None:
            return {"role": "assistant", "content": None}, None
        if abort_event is not None and abort_event.is_set():
            raise TurnAborted()
        return _completion_to_dict(result), result.usage

    observer.on_status("Thinking...")
    preempted = False
    acc = _CompletionAccumulator()
    usage: Usage | None = None
    try:
        stream_handle, preempted = await _await_or_preempt(
            client.stream(model=model, messages=full_messages, tools=tools, effort=effort),
            preempt_task,
            abort_event,
            cleanup_handle=True,
        )
        if not preempted and stream_handle is not None:
            usage, preempted = await _consume_stream_handle(
                stream_handle,
                acc=acc,
                observer=observer,
                abort_event=abort_event,
                steering_queue=steering_queue,
                preempt_task=preempt_task,
                emitted=emitted,
            )
    except TurnAborted:
        raise
    except asyncio.CancelledError:
        if abort_event is not None and abort_event.is_set():
            raise TurnAborted() from None
        raise
    except Exception:
        if abort_event is not None and abort_event.is_set():
            raise TurnAborted() from None
        raise
    finally:
        if preempt_task is not None and not preempt_task.done():
            preempt_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await preempt_task
        observer.on_status(None)

    if preempted:
        acc.clear()
    msg = _completion_to_dict(acc.build())
    if acc.thinking_text:
        msg["reasoning"] = acc.thinking_text
    return msg, usage


async def _call_model(
    client: LLMProvider,
    model: str,
    full_messages: Sequence[Mapping[str, Any]],
    *,
    tools: Sequence[ToolDef],
    stream: bool,
    observer: TurnObserver = NO_OBSERVER,
    effort: str | None = None,
    abort_event: asyncio.Event | None = None,
    steering_queue: asyncio.Queue[str] | None = None,
) -> tuple[ChatMessage, Usage | None]:
    """Async provider call with bounded exponential backoff on transient 429/5xx errors."""
    for attempt in range(_MAX_TRANSIENT_RETRIES + 1):
        emitted = [False]
        try:
            return await _call_model_once(
                client,
                model,
                full_messages,
                tools=tools,
                stream=stream,
                observer=observer,
                effort=effort,
                abort_event=abort_event,
                steering_queue=steering_queue,
                emitted=emitted,
            )
        except (ProviderError, OSError, *_httpx2_error_types("HTTPError")) as exc:
            if emitted[0] or attempt >= _MAX_TRANSIENT_RETRIES or not _is_transient_provider_error(exc):
                raise
            delay = _retry_delay_seconds(exc, attempt)
            if isinstance(exc, ProviderError):
                if exc.status_code == 429:
                    label = f"Rate limited; retrying in {delay:.1f}s..."
                elif exc.status_code is None and exc.__cause__ is not None:
                    label = f"Network error ({exc.__cause__.__class__.__name__}); retrying in {delay:.1f}s..."
                else:
                    label = f"Provider error ({exc.status_code}); retrying in {delay:.1f}s..."
            else:
                label = f"Network error ({exc.__class__.__name__}); retrying in {delay:.1f}s..."
            observer.on_status(label)
            try:
                reason = await _sleep_interruptible(delay, abort_event, steering_queue)
            finally:
                observer.on_status(None)
            if reason == "abort":
                raise TurnAborted() from None
            if reason == "steer":
                return {"role": "assistant", "content": None}, None
    raise AssertionError("unreachable")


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
) -> tuple[list[tuple[str, str, str | None, float]], dict[int, str]]:
    """Parse tool calls into `(id, name, code, timeout_s)` quadruples plus validation errors."""
    parsed: list[tuple[str, str, str | None, float]] = []
    errors: dict[int, str] = {}
    for idx, tc in enumerate(tool_calls):
        fn_name = tc["function"]["name"]
        tc_id = tc["id"]
        if fn_name != "ipython":
            parsed.append((tc_id, fn_name, None, DEFAULT_CELL_TIMEOUT_S))
            continue
        try:
            args = json.loads(tc["function"]["arguments"] or "{}")
        except json.JSONDecodeError as exc:
            errors[idx] = f"Invalid JSON arguments for ipython: {exc}. Pass a JSON object with a 'code' string."
            parsed.append((tc_id, fn_name, None, DEFAULT_CELL_TIMEOUT_S))
            continue
        if not isinstance(args, dict) or not isinstance(args.get("code", ""), str):
            errors[idx] = "Invalid arguments for ipython: expected a JSON object with a string 'code' field."
            parsed.append((tc_id, fn_name, None, DEFAULT_CELL_TIMEOUT_S))
            continue
        raw_timeout = args.get("timeout")
        timeout = DEFAULT_CELL_TIMEOUT_S
        if raw_timeout is not None:
            if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)) or raw_timeout <= 0:
                errors[idx] = (
                    "Invalid arguments for ipython: 'timeout' must be a positive number of seconds. "
                    "Omit it for the default."
                )
                parsed.append((tc_id, fn_name, None, timeout))
                continue
            timeout = min(float(raw_timeout), MAX_TIMEOUT_S)
        parsed.append((tc_id, fn_name, args.get("code", ""), timeout))
    return parsed, errors


async def _await_cells_or_abort(
    cell_tasks: list[asyncio.Task[CellResult | KeyboardInterrupt]],
    abort_event: asyncio.Event | None,
) -> list[CellResult]:
    abort_task: asyncio.Task[bool] | None = asyncio.create_task(abort_event.wait()) if abort_event is not None else None
    pending: set[asyncio.Task[Any]] = set(cell_tasks)
    if abort_task is not None:
        pending.add(abort_task)
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            if abort_task is not None and abort_task in done:
                raise TurnAborted()
            for task in done:
                if task.cancelled():
                    raise asyncio.CancelledError()
                exc = task.exception()
                if exc is not None:
                    raise exc
                val = task.result()
                if isinstance(val, KeyboardInterrupt):
                    raise val
            if all(t.done() for t in cell_tasks):
                break
        out: list[CellResult] = []
        for task in cell_tasks:
            val = task.result()
            if isinstance(val, KeyboardInterrupt):
                raise val
            out.append(val)
        return out
    finally:
        to_cancel = [t for t in (*cell_tasks, *((abort_task,) if abort_task is not None else ())) if not t.done()]
        for task in to_cancel:
            task.cancel()
        for task in to_cancel:
            with contextlib.suppress(BaseException):
                await task


async def _execute_ipython_calls(
    kernel: Kernel,
    parsed_calls: list[tuple[str, str, str | None, float]],
    ipython_indices: list[int],
    tool_calls: Sequence[ToolCallDict],
    assistant_dict: ChatMessage,
    messages: _MessageList,
    *,
    observer: TurnObserver,
    abort_event: asyncio.Event | None,
    parse_errors: dict[int, str] | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
) -> dict[int, CellResult]:
    results_by_idx: dict[int, CellResult] = {}
    if not ipython_indices:
        return results_by_idx
    for i in ipython_indices:
        tc_id, _, code, _ = parsed_calls[i]
        observer.on_tool_call(tc_id, code or "")
    observer.on_status("Running ipython...")

    async def _run_one_cell(idx: int) -> CellResult | KeyboardInterrupt:
        tc_id, _, raw_code, cell_timeout = parsed_calls[idx]
        code_str = raw_code or ""
        t0 = time.monotonic()
        try:
            cell_res = await kernel.exec_cell(code_str, timeout=cell_timeout)
        except KeyboardInterrupt as ki:
            return ki
        duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
        helpers = cell_res.helper_calls if cell_res.helper_calls is not None else extract_helper_calls(code_str)
        await asyncio.to_thread(
            record_cell_trace,
            CellTraceEntry(
                ts=time.time(),
                session_id=session_id,
                run_id=run_id,
                cell_id=tc_id,
                duration_ms=duration_ms,
                ok=cell_res.ok,
                error_type=None if cell_res.ok else extract_error_type(cell_res.stderr),
                helpers=helpers,
                stdout_preview=truncate_preview(cell_res.stdout),
                stderr_preview=truncate_preview(cell_res.stderr),
            ),
        )
        return cell_res

    try:
        if abort_event is not None and abort_event.is_set():
            raise TurnAborted()
        cell_tasks = [asyncio.create_task(_run_one_cell(i)) for i in ipython_indices]
        results = await _await_cells_or_abort(cell_tasks, abort_event)
        for i, cell_res in zip(ipython_indices, results, strict=True):
            results_by_idx[i] = cell_res
    except (KeyboardInterrupt, TurnAborted, asyncio.CancelledError) as exc:
        observer.on_status(None)
        kernel.interrupt()
        marker = _abort_marker(exc, abort_event)
        for idx, rem_tc in enumerate(tool_calls):
            content = parse_errors[idx] if parse_errors is not None and idx in parse_errors else marker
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
    parsed_calls: list[tuple[str, str, str | None, float]],
    results_by_idx: dict[int, CellResult],
    messages: _MessageList,
    observer: TurnObserver,
    parse_errors: dict[int, str] | None = None,
) -> None:
    step_images: list[dict[str, str]] = []
    for i, (tc_id, fn_name, _, _) in enumerate(parsed_calls):
        if fn_name != "ipython" or (parse_errors is not None and i in parse_errors):
            if parse_errors is not None and i in parse_errors:
                content = parse_errors[i]
            else:
                content = f"Unknown tool: {fn_name}. Available tool: ipython."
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
        messages.append({"role": "tool", "tool_call_id": tc_id, "content": cell_res.format_for_model()})
    if step_images:
        media_parts = [
            MediaAttachment(
                mime_type=img["mime_type"],
                data_b64=img["data"],
                label=img.get("label") or "attachment",
            ).to_openai_part()
            for img in step_images
        ]
        all_images = all(p.get("type") == "image_url" for p in media_parts)
        header = (
            "[tool-images] Attached image(s) from tool output:"
            if all_images
            else "[tool-media] Attached media from tool output:"
        )
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": header},
                    *media_parts,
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


def _bind_todo_handler(
    kernel: Kernel,
    current_todos: list[TodoItem],
    observer: TurnObserver,
    todo_sink: TodoStore | None,
    progress: ProgressCheckpointer,
    step_todo_applied: list[bool],
) -> Callable[[], None]:
    """Attach the per-turn `todo.update` RPC handler to *kernel*; return an unbind callback."""
    setter = getattr(kernel, "set_todo_handler", None)
    if not callable(setter):
        return lambda: None
    caller_loop = asyncio.get_running_loop()

    async def _apply_async(raw_todos: Any) -> dict[str, Any]:
        from quartz.core.todo import format_todo_progress_line, merge_todos

        sink_todos = getattr(todo_sink, "todos", None)
        if isinstance(sink_todos, list) and not sink_todos and current_todos:
            current_todos.clear()
        items = normalize_todos(raw_todos)
        stored = merge_todos(current_todos, items)
        if todo_sink is not None:
            try:
                payload = [dict(item) for item in stored]
                if isinstance(todo_sink, TodoStore):
                    await asyncio.to_thread(todo_sink.set_todos, payload)
                else:
                    await asyncio.to_thread(todo_sink, payload)  # type: ignore[arg-type]
            except Exception as exc:
                raise RuntimeError(f"Error persisting todo list: {exc}") from exc
        current_todos[:] = stored
        try:
            observer.on_todo([dict(item) for item in stored])
        except Exception:
            logger.debug("TurnObserver.on_todo raised", exc_info=True)
        progress.note_todo_update()
        step_todo_applied[0] = True
        message = (
            f"Todo list updated: {format_todo_progress_line(stored)} completed." if stored else "Todo list cleared."
        )
        return {"todos": stored, "message": message}

    async def _handle_todo_rpc(raw_todos: Any) -> dict[str, Any]:
        if asyncio.get_running_loop() is caller_loop:
            return await _apply_async(raw_todos)
        cfut = asyncio.run_coroutine_threadsafe(_apply_async(raw_todos), caller_loop)
        return await asyncio.wrap_future(cfut)

    setter(_handle_todo_rpc)
    return lambda: setter(None)


def _handle_progress_refusal(
    progress: ProgressCheckpointer,
    assistant_dict: ChatMessage,
    tool_calls: Sequence[ToolCallDict],
    messages: _MessageList,
    text_content: str,
) -> bool:
    answered = bool(text_content.strip())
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
    step_todo_applied: list[bool],
    session_id: str | None = None,
    run_id: str | None = None,
) -> None:
    """Execute one assistant tool-call step and append every tool result."""
    parsed_calls, parse_errors = _parse_tool_calls(tool_calls)
    ipython_indices = [i for i, (_, fn, _, _) in enumerate(parsed_calls) if fn == "ipython" and i not in parse_errors]
    step_todo_applied[0] = False
    results_by_idx = await _execute_ipython_calls(
        kernel,
        parsed_calls,
        ipython_indices,
        tool_calls,
        assistant_dict,
        messages,
        observer=observer,
        abort_event=abort_event,
        parse_errors=parse_errors,
        session_id=session_id,
        run_id=run_id,
    )
    _append_tool_results(parsed_calls, results_by_idx, messages, observer, parse_errors)
    progress.record(len(ipython_indices), todo_activity=step_todo_applied[0])
    if abort_event is not None and abort_event.is_set():
        raise TurnAborted()
    _drain_steering(steering_queue, messages, observer)


async def agent_loop(
    client: LLMProvider,
    model: str,
    system_prompt: str,
    messages: _MessageList,
    kernel: Kernel,
    *,
    observer: TurnObserver = NO_OBSERVER,
    max_context_tokens: int = 128_000,
    compact_reserve_tokens: int = 16_384,
    keep_recent_tokens: int = DEFAULT_KEEP_RECENT_TOKENS,
    stream: bool = True,
    usage_stats: TurnUsage | None = None,
    initial_prompt_tokens: int = 0,
    effort: str | None = None,
    abort_event: asyncio.Event | None = None,
    steering_queue: asyncio.Queue[str] | None = None,
    progress_every: int = 0,
    todo_sink: TodoStore | None = None,
    initial_todos: Sequence[TodoItem] | None = None,
    meter: bool = True,
) -> tuple[str, _MessageList, int]:
    """Run the agent loop (`ipython` cells with host-delegated `update_todo` helper).

    `todo_sink` persists each validated task list (the runtime passes the
    session); `initial_todos` seeds the in-turn list, defaulting to whatever
    is recoverable from `messages`.
    """
    messages[:] = repair_dangling_tool_calls(messages)
    current_todos = _seed_todos(messages, initial_todos)
    progress = ProgressCheckpointer(progress_every)
    step_todo_applied = [False]
    unbind_todo = _bind_todo_handler(kernel, current_todos, observer, todo_sink, progress, step_todo_applied)
    last_prompt_tokens = initial_prompt_tokens
    measured_count = max(0, len(messages) - 1) if initial_prompt_tokens > 0 else 0
    system_tokens = estimate_context_tokens([{"role": "system", "content": system_prompt}])
    compact_threshold = max(4096, max_context_tokens - compact_reserve_tokens)
    overflow_recoveries = 0
    loop_step = 0
    pending_meter: Mapping[str, Any] | None = None
    strip_cache: StripCache = {}
    active_usage = usage_stats if usage_stats is not None else TurnUsage()
    known_cost = lookup_pricing(model) is not None
    raw_sid = getattr(todo_sink, "id", None) or getattr(observer, "session_id", None)
    effective_session_id = raw_sid if isinstance(raw_sid, str) and raw_sid else None
    raw_rid = getattr(observer, "run_id", None) or getattr(todo_sink, "run_id", None)
    effective_run_id = raw_rid if isinstance(raw_rid, str) and raw_rid else None

    try:
        while True:
            if abort_event is not None and abort_event.is_set():
                raise TurnAborted()
            if notice := drain_bash_events(kernel, messages):
                observer.on_bash_notice(notice)
            current_tokens = (
                last_prompt_tokens + estimate_context_tokens(messages[measured_count:])
                if last_prompt_tokens > 0
                else system_tokens + estimate_context_tokens(messages)
            )
            if current_tokens >= compact_threshold and len(messages) > 1:
                _, new_tokens = await _compact_and_update(
                    client,
                    model,
                    messages,
                    kernel,
                    budget=max(0, compact_threshold - system_tokens),
                    keep_tokens=keep_recent_tokens,
                    system_tokens=system_tokens,
                    observer=observer,
                )
                if new_tokens is not None:
                    last_prompt_tokens, measured_count = new_tokens, len(messages)
                strip_cache.clear()
            if (update_request := progress.take(user_was_told=announced_to_user(messages))) is not None:
                messages.append(update_request)

            wire_messages = prepare_wire_messages(messages, strip_cache=strip_cache)
            full_messages: list[Mapping[str, Any]] = _WireMessages(
                [{"role": "system", "content": system_prompt}, *wire_messages]
            )
            if pending_meter is not None:
                if update_request is not None and len(full_messages) >= 2:
                    full_messages.insert(-1, pending_meter)
                else:
                    full_messages.append(pending_meter)
            try:
                assistant_dict, usage = await _call_model(
                    client,
                    model,
                    full_messages,
                    tools=TOOLS,
                    stream=stream,
                    observer=observer,
                    effort=effort,
                    abort_event=abort_event,
                    steering_queue=steering_queue,
                )
            except ContextOverflowError:
                if overflow_recoveries >= 1:
                    raise
                overflow_recoveries += 1
                forced, new_tokens = await _compact_and_update(
                    client,
                    model,
                    messages,
                    kernel,
                    budget=None,
                    keep_tokens=max(4_000, keep_recent_tokens // 2),
                    system_tokens=system_tokens,
                    observer=observer,
                )
                if new_tokens is not None:
                    last_prompt_tokens, measured_count = new_tokens, len(messages)
                strip_cache.clear()
                if forced.reason is not CompactionReason.SUMMARIZED:
                    raise
                continue

            if usage and usage.input_tokens:
                last_prompt_tokens = int(usage.input_tokens)
                measured_count = len(messages)
            if usage is not None:
                raw_cost = getattr(usage, "cost_usd", None)
                if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and raw_cost >= 0.0:
                    known_cost = True
                active_usage.update(usage, model=model)
            loop_step += 1

            tool_calls = assistant_dict.get("tool_calls") or []
            if (
                not tool_calls
                and assistant_dict.get("content") is None
                and _drain_steering(steering_queue, messages, observer)
            ):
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
                kernel,
                tool_calls,
                assistant_dict,
                messages,
                progress,
                observer=observer,
                abort_event=abort_event,
                steering_queue=steering_queue,
                step_todo_applied=step_todo_applied,
                session_id=effective_session_id,
                run_id=effective_run_id,
            )
            if meter:
                current_ctx = (
                    last_prompt_tokens + estimate_context_tokens(messages[measured_count:])
                    if last_prompt_tokens > 0
                    else system_tokens + estimate_context_tokens(messages)
                )
                pending_meter = meter_message(
                    step=loop_step,
                    context_tokens=current_ctx,
                    max_context_tokens=max_context_tokens,
                    total_input_tokens=active_usage.total_prompt_tokens,
                    total_cached_tokens=active_usage.total_cached_tokens,
                    total_output_tokens=active_usage.total_completion_tokens,
                    total_cost_usd=active_usage.total_cost_usd if known_cost else None,
                )
    finally:
        unbind_todo()
