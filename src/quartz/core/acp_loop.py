"""Direct ACP loop: email turns forwarded verbatim to an ACP agent.

Installed as the gateway `loop_fn` for a dedicated direct-agent
inbox. The loop speaks the same call convention as `agent_loop`
(see `core.turn.run_turn`), but instead of driving the Quartz model
+ kernel cells it forwards the latest user turn to a pinned ACP
session owned by an `AgyManager`, streams agent updates into the
turn observer, and appends the agent's reply to the session
messages. Harness-notice turns (background bash/cron wakes, which
arrive as user-role text) fall back to the normal `agent_loop`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from quartz.acp.manager import AgyManager
from quartz.acp.types import SessionSettings
from quartz.core.background import is_bash_notice_text
from quartz.core.events import NO_OBSERVER, TurnObserver
from quartz.core.loop import TurnAborted, agent_loop
from quartz.kernel.base import CellResult

logger = logging.getLogger(__name__)

_MAX_IMAGE_DATA_CHARS = 28 * 1024 * 1024


def _image_block_from_part(part: dict[str, Any]) -> dict[str, Any] | None:
    image_url = part.get("image_url")
    url = image_url.get("url") if isinstance(image_url, dict) else None
    if not isinstance(url, str) or not url.startswith("data:") or ";base64," not in url:
        return None
    header, data = url.split(",", 1)
    mime = header[len("data:"):-len(";base64")] or "image/png"
    if len(data) > _MAX_IMAGE_DATA_CHARS:
        return None
    return {"type": "image", "mimeType": mime, "data": data}


def extract_prompt_blocks(content: Any) -> tuple[str, list[dict[str, Any]]]:
    """Extract (plain_text, ACP prompt blocks) from a user message content."""
    if isinstance(content, str):
        return content, ([{"type": "text", "text": content}] if content else [])
    if not isinstance(content, list):
        return "", []
    text_parts: list[str] = []
    blocks: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type == "text" and isinstance(part.get("text"), str):
            text_parts.append(str(part["text"]))
        elif part_type == "image_url":
            block = _image_block_from_part(part)
            if block is not None:
                blocks.append(block)
    text = chr(10).join(text_parts)
    if text:
        blocks.insert(0, {"type": "text", "text": text})
    return text, blocks


def _settings_from_session(session: Any, manager: AgyManager) -> SessionSettings | None:
    model = getattr(session, "acp_model", None)
    thought = getattr(session, "acp_thought_level", None)
    mode = getattr(session, "acp_mode", None)
    if not (isinstance(model, str) and model.strip()):
        model = None
    if not (isinstance(thought, str) and thought.strip()):
        thought = None
    if not (isinstance(mode, str) and mode.strip()):
        mode = None
    if model is None and thought is None and mode is None:
        return None
    return SessionSettings(model=model, thought_level=thought, mode=mode or manager.config.mode)


def _make_update_sink(observer: TurnObserver) -> Callable[[dict[str, Any]], None]:
    def sink(update: dict[str, Any]) -> None:
        kind = str(update.get("sessionUpdate") or "")
        if kind == "agent_message_chunk":
            content = update.get("content")
            text = content.get("text") if isinstance(content, dict) else None
            if isinstance(text, str) and text:
                observer.on_text_delta(text)
        elif kind == "agent_thought_chunk":
            content = update.get("content")
            text = content.get("text") if isinstance(content, dict) else None
            if isinstance(text, str) and text:
                observer.on_thinking_delta(text)
        elif kind == "tool_call":
            tool_id = str(update.get("toolCallId") or "")
            label = str(update.get("title") or update.get("name") or update.get("kind") or "tool call")
            observer.on_tool_call(tool_id, label)
        elif kind == "tool_call_update":
            status = str(update.get("status") or "")
            if status not in ("completed", "complete", "succeeded", "success", "failed", "error", "cancelled", "canceled"):
                return
            tool_id = str(update.get("toolCallId") or "")
            ok = status in ("completed", "complete", "succeeded", "success")
            observer.on_tool_result(
                tool_id,
                CellResult(ok=ok, stdout="", stderr="" if ok else status, result=None),
            )
        elif kind == "plan":
            observer.on_status("Planning...")

    return sink


def _persist_binding(session: Any, handle: Any) -> None:
    setter = getattr(session, "set_acp_binding", None)
    if not callable(setter):
        return
    try:
        setter(
            session_id=handle.session_id,
            cwd=handle.cwd,
            model=handle.model,
            thought_level=handle.thought_level,
            mode=handle.mode,
        )
    except Exception:
        logger.warning("Failed to persist ACP session binding", exc_info=True)


def make_direct_loop(manager: AgyManager) -> Callable[..., Any]:
    """Build the gateway `loop_fn` that forwards user turns to `manager`'s agent."""

    async def acp_loop(
        client: Any,
        model: str,
        system_prompt: str,
        messages: list[dict[str, Any]],
        kernel: Any,
        *,
        observer: TurnObserver = NO_OBSERVER,
        max_context_tokens: int = 128_000,
        compact_reserve_tokens: int = 16_384,
        keep_recent_tokens: int = 0,
        usage_stats: Any = None,
        initial_prompt_tokens: int = 0,
        effort: str | None = None,
        abort_event: asyncio.Event | None = None,
        steering_queue: Any = None,
        progress_every: int = 0,
        todo_sink: Any = None,
        initial_todos: Any = None,
        meter: bool = True,
    ) -> tuple[str, list[dict[str, Any]], int]:
        text, blocks = extract_prompt_blocks(messages[-1].get("content")) if messages else ("", [])
        last_role = messages[-1].get("role") if messages else None
        if last_role != "user" or is_bash_notice_text(text) or not blocks:
            return await agent_loop(
                client,
                model,
                system_prompt,
                messages,
                kernel,
                observer=observer,
                max_context_tokens=max_context_tokens,
                compact_reserve_tokens=compact_reserve_tokens,
                keep_recent_tokens=keep_recent_tokens,
                usage_stats=usage_stats,
                initial_prompt_tokens=initial_prompt_tokens,
                effort=effort,
                abort_event=abort_event,
                steering_queue=steering_queue,
                progress_every=progress_every,
                todo_sink=todo_sink,
                initial_todos=initial_todos,
                meter=meter,
            )
        session = todo_sink
        session_key = str(getattr(session, "id", "") or "direct-default")
        settings = _settings_from_session(session, manager)
        resume_session_id = getattr(session, "acp_session_id", None)
        resume_cwd = getattr(session, "acp_cwd", None)
        handle = await manager.ensure_session(
            session_key,
            cwd=resume_cwd if isinstance(resume_cwd, str) and resume_cwd.strip() else None,
            settings=settings,
            resume_session_id=resume_session_id if isinstance(resume_session_id, str) and resume_session_id.strip() else None,
        )
        # Persist before prompting: an aborted turn must not desync meta.
        _persist_binding(session, handle)
        observer.on_status("Thinking...")
        base_sink = _make_update_sink(observer)
        saw_message = False

        def _sink(update: dict[str, Any]) -> None:
            nonlocal saw_message
            if str(update.get("sessionUpdate") or "") == "agent_message_chunk":
                content = update.get("content")
                if isinstance(content, dict) and isinstance(content.get("text"), str) and content["text"]:
                    saw_message = True
            base_sink(update)

        try:
            result = await manager.prompt(
                handle,
                blocks,
                abort_event=abort_event,
                on_update=_sink,
            )
            if (
                not saw_message
                and result.stop_reason != "cancelled"
                and not (abort_event is not None and abort_event.is_set())
            ):
                # Agents sometimes end a turn right after tool calls with
                # no user-visible text. One follow-up in the same session
                # lets the agent answer from its own tool results instead
                # of surfacing the manager's synthetic tool-call summary.
                followup = await manager.prompt(
                    handle,
                    [
                        {
                            "type": "text",
                            "text": (
                                "Your previous turn ended after tool calls without a user-visible reply. "
                                "Based on the tool results already in this conversation, reply now with the "
                                "final answer to the original request. Do not rerun tools unless needed to "
                                "produce the answer."
                            ),
                        }
                    ],
                    abort_event=abort_event,
                    on_update=_sink,
                )
                if saw_message or followup.stop_reason == "cancelled":
                    result = followup
        except asyncio.CancelledError:
            if abort_event is not None and abort_event.is_set():
                messages.append({"role": "assistant", "content": "[aborted by user]"})
                raise TurnAborted() from None
            raise
        finally:
            observer.on_status(None)
        reply = result.text.strip() or "(ACP agent returned no text)"
        if result.stop_reason == "cancelled" and abort_event is not None and abort_event.is_set():
            messages.append({"role": "assistant", "content": "[aborted by user]"})
            raise TurnAborted()
        messages.append({"role": "assistant", "content": reply})
        return reply, messages, 0

    return acp_loop


__all__ = ["extract_prompt_blocks", "make_direct_loop"]
