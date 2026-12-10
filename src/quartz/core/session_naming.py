"""Automatic session naming on interactive exit using the active agent context."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from typing import TYPE_CHECKING, Any, cast

from quartz.core.images import prune_old_images
from quartz.core.loop import TOOLS
from quartz.core.session import repair_dangling_tool_calls

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

logger = logging.getLogger(__name__)

__all__ = [
    "AUTO_NAME_PROMPT",
    "AUTO_NAME_TIMEOUT_S",
    "MAX_SESSION_NAME_CHARS",
    "auto_name_session",
    "auto_name_session_sync",
    "sanitize_session_name",
    "should_auto_name",
]

AUTO_NAME_PROMPT = (
    "[session-name] Give this session a short, specific title (3–6 words, plain text, "
    "no quotes, no markdown, no trailing period) summarizing what we worked on. "
    "Output ONLY the title."
)

AUTO_NAME_TIMEOUT_S = 8.0
MAX_SESSION_NAME_CHARS = 60

_LEADING_DECORATION_RE = re.compile(r"^(?:[#>*\-•]+\s*)+")
_TRAILING_PUNCT_RE = re.compile(r"[.:;!?\s]+$")
_WRAPPER_CHARS = "\"'`*_"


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


async def auto_name_session(
    rt: AgentRuntime,
    *,
    timeout_s: float = AUTO_NAME_TIMEOUT_S,
) -> str | None:
    """Ask the active session's model for a concise title and persist it if still unnamed.

    Reuses the exact `[system_prompt, *prune_old_images(messages)]` prefix and
    `TOOLS` from the session to maximize provider prompt-cache hits, without
    mutating `rt.messages` or writing the synthetic prompt to the JSONL log.
    """
    if not should_auto_name(rt):
        return None
    try:
        client, model = await _resolve_client_and_model(rt)
        if not callable(getattr(client, "complete", None)):
            return None
        repaired = repair_dangling_tool_calls(list(rt.messages))
        full_messages: list[dict[str, Any]] = [
            {"role": "system", "content": rt.system_prompt},
            *prune_old_images(repaired),
            {"role": "user", "content": AUTO_NAME_PROMPT},
        ]
        result = await asyncio.wait_for(
            client.complete(
                model=model,
                messages=full_messages,
                tools=TOOLS,
                effort="low",
            ),
            timeout=timeout_s,
        )
    except (TimeoutError, asyncio.CancelledError, KeyboardInterrupt):
        return None
    except Exception:
        logger.debug("Auto-naming session on exit failed", exc_info=True)
        return None

    title = sanitize_session_name(getattr(result, "text", "") or "")
    if not title:
        return None
    # Re-check right before saving so a name set concurrently is never overwritten.
    existing = getattr(rt.active_session, "name", None)
    if isinstance(existing, str) and existing.strip():
        return None
    try:
        return rt.active_session.set_name(title)
    except Exception:
        logger.debug("Persisting auto-generated session name failed", exc_info=True)
        return None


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
    except (KeyboardInterrupt, SystemExit):
        return None
    except Exception:
        logger.debug("Sync auto-naming session on exit failed", exc_info=True)
        return None
