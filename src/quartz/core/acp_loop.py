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
from pathlib import Path
from typing import Any, cast

from quartz.acp.manager import AgyManager
from quartz.acp.types import SessionSettings
from quartz.core.background import is_bash_notice_text
from quartz.core.events import NO_OBSERVER, TurnObserver
from quartz.core.loop import TurnAborted, agent_loop
from quartz.core.runtime import AgentRuntime, ModelConfig, RuntimeOptions, SessionState
from quartz.core.session import Session
from quartz.errors import SessionNotFoundError
from quartz.kernel.base import CellResult

logger = logging.getLogger(__name__)

_MAX_IMAGE_DATA_CHARS = 28 * 1024 * 1024


def _image_block_from_part(part: dict[str, Any]) -> dict[str, Any] | None:
    image_url = part.get("image_url")
    url = image_url.get("url") if isinstance(image_url, dict) else None
    if not isinstance(url, str) or not url.startswith("data:") or ";base64," not in url:
        return None
    header, data = url.split(",", 1)
    mime = header[len("data:") : -len(";base64")] or "image/png"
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


def _settings_from_session(session: Any) -> SessionSettings | None:
    # Model/thought stay pinned per thread (prompt-cache stability); mode
    # is intentionally NOT restored from the binding -- it follows the
    # live config on every turn (see SessionSettings.mode).
    model = getattr(session, "acp_model", None)
    thought = getattr(session, "acp_thought_level", None)
    if not (isinstance(model, str) and model.strip()):
        model = None
    if not (isinstance(thought, str) and thought.strip()):
        thought = None
    if model is None and thought is None:
        return None
    return SessionSettings(model=model, thought_level=thought, mode=None)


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
            if status not in (
                "completed",
                "complete",
                "succeeded",
                "success",
                "failed",
                "error",
                "cancelled",
                "canceled",
            ):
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
        settings = _settings_from_session(session)
        resume_session_id = getattr(session, "acp_session_id", None)
        resume_cwd = getattr(session, "acp_cwd", None)
        observer.on_status("Thinking...")
        try:
            result = await manager.run_turn(
                session_key,
                blocks,
                cwd=resume_cwd if isinstance(resume_cwd, str) and resume_cwd.strip() else None,
                settings=settings,
                resume_session_id=(
                    resume_session_id if isinstance(resume_session_id, str) and resume_session_id.strip() else None
                ),
                # Persist under the prompt lock immediately before prompting
                # so an aborted turn or eviction recovery never desyncs meta.
                on_binding=lambda handle: _persist_binding(session, handle),
                abort_event=abort_event,
                on_update=_make_update_sink(observer),
            )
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


class _NullKernel:
    """No-op kernel placeholder for direct ACP threads (no IPython worker)."""

    def interrupt(self) -> None:
        pass

    def close(self) -> None:
        pass

    def running_cron_count(self) -> int:
        return 0

    def running_bash_count(self) -> int:
        return 0


def make_direct_runtime_factory(
    cwd: Path,
    *,
    sessions_dir: Path | None = None,
) -> Callable[..., AgentRuntime]:
    """Build a lightweight `AgentRuntime` factory for `--acp-direct` threads.

    Avoids spawning an IPython kernel, connecting host MCP pools, or
    resolving Quartz LLM credentials when turns are forwarded directly to
    an external ACP agent.
    """
    resolved_cwd = Path(cwd).expanduser().resolve()

    def _factory(*, resume_id: str | None = None) -> AgentRuntime:
        if resume_id:
            target_id = Session.resolve_resume_target(resume_id, resolved_cwd, sessions_dir=sessions_dir)
            if not target_id:
                raise SessionNotFoundError(resolved_cwd)
            session, messages = Session.load(target_id, sessions_dir=sessions_dir)
        else:
            session, messages = Session.create(resolved_cwd, sessions_dir=sessions_dir), []
        return AgentRuntime.from_configs(
            cwd=resolved_cwd,
            kernel=cast(Any, _NullKernel()),
            client=cast(Any, None),
            model_config=ModelConfig(
                provider_name="acp",
                model="acp-direct",
                effort="",
                system_prompt="",
                max_context_tokens=0,
                compact_reserve_tokens=0,
                keep_recent_tokens=0,
            ),
            session_state=SessionState(session=session, messages=messages),
            options=RuntimeOptions(channel=True, meter=False),
        )

    return _factory


__all__ = ["extract_prompt_blocks", "make_direct_loop", "make_direct_runtime_factory"]
