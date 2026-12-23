"""Automatic session naming using a compact prompt, background scheduling, and live-loop exit."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import logging
import os
import re
import sys
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, TextIO, cast

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

logger = logging.getLogger(__name__)

__all__ = [
    "AUTO_NAME_PROMPT",
    "AUTO_NAME_SYSTEM_PROMPT",
    "AUTO_NAME_TIMEOUT_S",
    "EXIT_AUTO_NAME_TIMEOUT_S",
    "MAX_SESSION_NAME_CHARS",
    "auto_name_session",
    "auto_name_session_sync",
    "build_auto_name_messages",
    "cancel_pending_auto_name",
    "emit_session_title",
    "format_osc7501_session",
    "resolve_session_title",
    "sanitize_session_name",
    "schedule_auto_name",
    "should_auto_name",
]

_LAST_EMITTED_SESSION_META: tuple[str | None, str | None] | None = None
_PENDING_AUTO_NAME_TASKS: dict[str, asyncio.Task[str | None]] = {}
_BG_ATTEMPTED_SESSIONS: dict[str, None] = {}
_MAX_BG_ATTEMPTED_SESSIONS = 512


def _truncate_utf8(text: str, max_bytes: int) -> bytes:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return raw
    return raw[:max_bytes].decode("utf-8", errors="ignore").encode("utf-8")


def format_osc7501_session(session_id: str | None = None, *, title: str | None = None) -> str:
    """Build an OSC 7501 session metadata sequence for OSC 7501-aware terminal hosts."""
    parts = ["state=session", "app=quartz"]
    if session_id:
        parts.append(f"session_id={session_id}")
    cleaned = " ".join(title.split()) if isinstance(title, str) and title.strip() else ""
    if cleaned:
        encoded = base64.b64encode(_truncate_utf8(cleaned, 192)).decode("ascii")
        parts.append(f"title_b64={encoded}")
    else:
        parts.append("title_b64=")
    return f"\x1b]7501;{';'.join(parts)}\x1b\\"


def emit_session_title(
    session: object,
    messages: Any = None,
    *,
    stream: TextIO | None = None,
    force: bool = False,
) -> bool:
    """Emit OSC 7501 session metadata when running inside an OSC 7501 host (`QUARTZ_OSC7501=1`)."""
    global _LAST_EMITTED_SESSION_META
    if os.environ.get("QUARTZ_OSC7501") != "1":
        return False
    session_id = getattr(session, "id", None)
    sid = session_id if isinstance(session_id, str) and session_id else None
    title = resolve_session_title(session, messages)
    meta = (sid, title)
    if not force and meta == _LAST_EMITTED_SESSION_META:
        return False
    target = stream if stream is not None else (sys.__stdout__ if sys.__stdout__ is not None else sys.stdout)
    try:
        if target is None or (stream is None and not target.isatty()):
            return False
        target.write(format_osc7501_session(sid, title=title))
        target.flush()
    except Exception:
        return False
    _LAST_EMITTED_SESSION_META = meta
    return True


def resolve_session_title(session: object, messages: Any = None, *, max_chars: int = 50) -> str | None:
    """Return explicit session name, else truncated first user prompt, else None."""
    name = getattr(session, "name", None)
    if isinstance(name, str) and name.strip():
        return " ".join(name.split())
    if not messages:
        return None
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content", "")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = " ".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text")
        else:
            text = ""
        collapsed = " ".join(text.split())
        if collapsed and not collapsed.startswith("["):
            if len(collapsed) > max_chars:
                cut = collapsed[:max_chars].rsplit(" ", 1)[0].strip()
                return (cut or collapsed[:max_chars].strip()) + "…"
            return collapsed
    return None


AUTO_NAME_SYSTEM_PROMPT = (
    "Generate a short, specific title (3–6 words, plain text, no quotes, "
    "no markdown, no trailing punctuation) summarizing this coding session. "
    "Output ONLY the title."
)

AUTO_NAME_PROMPT = (
    "[session-name] Give this session a short, specific title (3–6 words, plain text, "
    "no quotes, no markdown, no trailing period) summarizing what we worked on. "
    "Output ONLY the title."
)

AUTO_NAME_TIMEOUT_S = 8.0
EXIT_AUTO_NAME_TIMEOUT_S = 4.0
MAX_SESSION_NAME_CHARS = 60

_FIRST_USER_MAX_CHARS = 600
_RECENT_USER_MAX_CHARS = 350
_ASSISTANT_MAX_CHARS = 300

_LEADING_DECORATION_RE = re.compile(r"^(?:[#>*\-•]+\s*)+")
_TRAILING_PUNCT_RE = re.compile(r"[.:;!?\s]+$")
_WRAPPER_CHARS = "\"'`*_"


def _extract_message_text(msg: Mapping[str, Any]) -> str:
    """Extract collapsed plain text from a chat message dict."""
    content = msg.get("content", "")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text")
    else:
        text = ""
    return " ".join(text.split())


def _truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars].rsplit(" ", 1)[0].strip()
    return (cut or text[:max_chars].strip()) + "…"


def build_auto_name_messages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Build a compact, tool-free prompt from the session's key user/assistant turns.

    Keeps input small (~200-500 tokens) so naming is fast regardless of transcript
    length, provider prompt-cache state, or idle time before exit.
    """
    user_texts: list[str] = []
    bracketed_user_texts: list[str] = []
    assistant_texts: list[str] = []

    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        role = msg.get("role")
        if role == "user":
            text = _extract_message_text(msg)
            if not text:
                continue
            if text.startswith("["):
                bracketed_user_texts.append(text)
            else:
                user_texts.append(text)
        elif role == "assistant":
            text = _extract_message_text(msg)
            if text:
                assistant_texts.append(text)

    if not user_texts:
        user_texts = bracketed_user_texts

    excerpt_lines: list[str] = []
    if user_texts:
        excerpt_lines.append(f"User: {_truncate_text(user_texts[0], _FIRST_USER_MAX_CHARS)}")
    if assistant_texts:
        excerpt_lines.append(f"Assistant: {_truncate_text(assistant_texts[0], _ASSISTANT_MAX_CHARS)}")
    if len(user_texts) > 1:
        for recent_user in user_texts[1:][-2:]:
            excerpt_lines.append(f"User: {_truncate_text(recent_user, _RECENT_USER_MAX_CHARS)}")
    if len(assistant_texts) > 1:
        excerpt_lines.append(f"Assistant: {_truncate_text(assistant_texts[-1], _ASSISTANT_MAX_CHARS)}")

    body = "\n".join(excerpt_lines)
    user_content = f"{body}\n\n{AUTO_NAME_PROMPT}" if body else AUTO_NAME_PROMPT
    return [
        {"role": "system", "content": AUTO_NAME_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


def sanitize_session_name(raw: str, *, max_chars: int = MAX_SESSION_NAME_CHARS) -> str | None:
    """Clean model output into a single-line plain-text session title, or ``None``."""
    if not isinstance(raw, str):
        return None
    line = next((part.strip() for part in raw.splitlines() if part.strip()), "")
    if not line:
        return None
    line = _LEADING_DECORATION_RE.sub("", line).strip()
    # Strip balanced or stray wrapper quotes/markdown emphasis from both ends.
    while line and line[0] in _WRAPPER_CHARS:
        line = line[1:].strip()
    while line and line[-1] in _WRAPPER_CHARS:
        line = line[:-1].strip()
    line = " ".join(line.split())
    line = _TRAILING_PUNCT_RE.sub("", line).strip()
    if not line:
        return None
    if len(line) > max_chars:
        cut = line[:max_chars].rsplit(" ", 1)[0].strip()
        line = cut if cut else line[:max_chars].strip()
    return line or None


def should_auto_name(rt: AgentRuntime) -> bool:
    """Return True when *rt* is an unnamed, non-empty interactive session ready to name."""
    if getattr(rt, "headless", False):
        return False
    messages = getattr(rt, "messages", None)
    if not messages or not any(isinstance(m, dict) and m.get("role") == "user" for m in messages):
        return False
    session = getattr(rt, "active_session", None)
    if session is None or not callable(getattr(session, "set_name", None)):
        return False
    existing_name = getattr(session, "name", None)
    if isinstance(existing_name, str) and existing_name.strip():
        return False
    client = getattr(rt, "client", None)
    if client is None:
        return False
    return callable(getattr(client, "complete", None)) or callable(getattr(client, "resolve", None))


async def _resolve_client_and_model(rt: AgentRuntime) -> tuple[Any, str]:
    """Return `(client, model)`, resolving a lazy provider wrapper if needed."""
    client: Any = rt.client
    model = rt.model
    resolve_fn = getattr(client, "resolve", None)
    if callable(resolve_fn):
        if inspect.iscoroutinefunction(resolve_fn):
            res = await resolve_fn()
        else:
            res = cast(Any, await asyncio.to_thread(resolve_fn))
        client = res[0]
        model = res[2]
    return client, model


async def _run_auto_name(
    rt: AgentRuntime,
    target_session: Any,
    messages_snapshot: list[dict[str, Any]],
    *,
    timeout_s: float,
) -> str | None:
    """Execute one compact naming completion and persist the title to *target_session*."""
    try:
        client, model = await _resolve_client_and_model(rt)
        if not callable(getattr(client, "complete", None)):
            return None
        naming_messages = build_auto_name_messages(messages_snapshot)
        result = await asyncio.wait_for(
            client.complete(
                model=model,
                messages=naming_messages,
                tools=None,
                effort="low",
            ),
            timeout=timeout_s,
        )
    except TimeoutError:
        logger.info("Auto-naming session on exit timed out after %.1fs", timeout_s)
        return None
    except asyncio.CancelledError, KeyboardInterrupt:
        return None
    except Exception:
        logger.info("Auto-naming session on exit failed", exc_info=True)
        return None

    title = sanitize_session_name(getattr(result, "text", "") or "")
    if not title:
        return None
    # Re-check right before saving so a name set concurrently is never overwritten.
    existing = getattr(target_session, "name", None)
    if isinstance(existing, str) and existing.strip():
        return None
    try:
        saved = await asyncio.to_thread(target_session.set_name, title)
    except Exception:
        logger.info("Persisting auto-generated session name failed", exc_info=True)
        return None
    if saved and getattr(rt, "active_session", None) is target_session:
        emit_session_title(target_session, getattr(rt, "messages", None))
    return saved


def schedule_auto_name(
    rt: AgentRuntime,
    *,
    timeout_s: float = AUTO_NAME_TIMEOUT_S,
) -> asyncio.Task[str | None] | None:
    """Start background auto-naming on the running loop once per unnamed session."""
    if not should_auto_name(rt):
        return None
    target_session = rt.active_session
    sid = getattr(target_session, "id", None)
    if not isinstance(sid, str) or not sid:
        return None
    existing_task = _PENDING_AUTO_NAME_TASKS.get(sid)
    if existing_task is not None and not existing_task.done():
        return existing_task
    if sid in _BG_ATTEMPTED_SESSIONS:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if len(_BG_ATTEMPTED_SESSIONS) >= _MAX_BG_ATTEMPTED_SESSIONS:
        oldest = next(iter(_BG_ATTEMPTED_SESSIONS))
        _BG_ATTEMPTED_SESSIONS.pop(oldest, None)
    _BG_ATTEMPTED_SESSIONS[sid] = None
    messages_snapshot = list(rt.messages)
    task: asyncio.Task[str | None] = loop.create_task(
        _run_auto_name(rt, target_session, messages_snapshot, timeout_s=timeout_s),
        name=f"auto-name-{sid}",
    )
    _PENDING_AUTO_NAME_TASKS[sid] = task
    task.add_done_callback(lambda _t, _sid=sid: _PENDING_AUTO_NAME_TASKS.pop(_sid, None))
    return task


def cancel_pending_auto_name(session_id: str | None = None) -> None:
    """Cancel an in-flight background auto-name task (for *session_id* or on current loop)."""
    if session_id is not None:
        task = _PENDING_AUTO_NAME_TASKS.pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    for sid, task in list(_PENDING_AUTO_NAME_TASKS.items()):
        if task.get_loop() is loop:
            _PENDING_AUTO_NAME_TASKS.pop(sid, None)
            if not task.done():
                task.cancel()


async def auto_name_session(
    rt: AgentRuntime,
    *,
    timeout_s: float = AUTO_NAME_TIMEOUT_S,
) -> str | None:
    """Ask the active session's model for a concise title and persist it if still unnamed.

    Uses a compact, tool-free excerpt of the session so naming stays fast even
    when prompt caches are cold, without mutating `rt.messages` or writing the
    synthetic prompt to the JSONL log. If a background naming task is already
    running for this session on the current loop, awaits that task instead of
    issuing a duplicate request.
    """
    if not should_auto_name(rt):
        return None
    target_session = rt.active_session
    sid = getattr(target_session, "id", None)
    if isinstance(sid, str):
        pending = _PENDING_AUTO_NAME_TASKS.get(sid)
        if (
            pending is not None
            and not pending.done()
            and pending is not asyncio.current_task()
            and pending.get_loop() is asyncio.get_running_loop()
        ):
            try:
                return await asyncio.wait_for(asyncio.shield(pending), timeout=timeout_s)
            except TimeoutError:
                logger.info("Auto-naming session on exit timed out after %.1fs", timeout_s)
                pending.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pending
                return None
            except asyncio.CancelledError, KeyboardInterrupt:
                pending.cancel()
                return None
            except Exception:
                logger.info("Auto-naming session on exit failed", exc_info=True)
                return None
    return await _run_auto_name(rt, target_session, list(rt.messages), timeout_s=timeout_s)


def auto_name_session_sync(
    rt: AgentRuntime,
    *,
    timeout_s: float = AUTO_NAME_TIMEOUT_S,
) -> str | None:
    """Synchronous wrapper for exit hooks; never raises and skips loop creation when unneeded."""
    if not should_auto_name(rt):
        return None
    try:
        return asyncio.run(auto_name_session(rt, timeout_s=timeout_s))
    except KeyboardInterrupt, SystemExit:
        return None
    except Exception:
        logger.info("Sync auto-naming session on exit failed", exc_info=True)
        return None
