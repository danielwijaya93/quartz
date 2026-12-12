"""Session replay rendering for resumed conversations."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from typing import Any

from rich.text import Text

from quartz.core.background import is_bash_notice_text
from quartz.core.events import CellResult
from quartz.core.images import content_to_text
from quartz.tui.render import (
    CellGroupBuffer,
    _active_printer,
    _render_gutter_block,
    _render_tool_call,
    _render_tool_result,
    render_user_prompt,
)

# Chunked replay budgets: yield to the event loop after this many messages or
# this much wall time in one slice, so a long resumed session paints
# incrementally instead of blocking first paint for ~1 ms per message.
_REPLAY_CHUNK_MESSAGES = 25
_REPLAY_CHUNK_SECONDS = 0.008


def _replay_chunks(
    messages: list[dict[str, Any]],
    cell_history: list[tuple[str, CellResult, float]],
    *,
    verbose: bool = False,
    cell_meta: dict[str, dict[str, Any]] | None = None,
    steering_indices: set[int] | None = None,
) -> Iterator[None]:
    """Render the replay one message at a time, yielding after each message.

    The body is the original synchronous replay; yielding per message lets
    the async driver interleave loop turns between slices. The trailing
    ``cell_group.flush()`` runs when the generator is exhausted (or closed,
    via GeneratorExit at the yield point, so a cancelled replay still flushes
    its buffered cell group rather than dropping it).
    """
    p = _active_printer()
    p.reset()
    cell_group = CellGroupBuffer()
    try:
        tool_outputs: dict[str, str] = {
            str(m["tool_call_id"]): str(m.get("content", ""))
            for m in messages
            if m.get("role") == "tool" and m.get("tool_call_id")
        }

        for idx, msg in enumerate(messages):
            role = msg.get("role")
            content = msg.get("content") or ""

            if role == "user":
                cell_group.flush()
                # One aggregated block per user turn (see below).
                text = content_to_text(content)
                if is_bash_notice_text(text):
                    # Bash notices are agent-only harness messages. Render nothing.
                    pass
                elif (text.startswith("[") and text.endswith("]")) or text.startswith(("[progress]", "[todo]", "[compaction-summary]", "[python-state")):
                    _render_gutter_block("notice", text)
                elif steering_indices and idx in steering_indices:
                    preview = text[:60] + ("..." if len(text) > 60 else "")
                    p.block(Text(f"[steering] {preview}", style="cyan"))
                else:
                    p.block(render_user_prompt(text))
            elif role == "assistant":
                if content:
                    # Do NOT flush buffered cells here: a user turn with
                    # several narrated assistant segments must replay as
                    # prose interleaved exactly as recorded, with its cells
                    # aggregated once at the next user/terminal boundary.
                    # Flushing per segment recreated the old per-narration
                    # chunking in resumed sessions.
                    p.markdown(str(content))
                for tc in msg.get("tool_calls") or []:
                    fn = tc.get("function", {})
                    if fn.get("name") != "ipython":
                        continue
                    try:
                        code = json.loads(fn.get("arguments") or "{}").get("code", "")
                    except json.JSONDecodeError:
                        code = fn.get("arguments") or ""
                    tc_id = str(tc.get("id", ""))
                    raw_out = tool_outputs.get(tc_id, "")
                    meta = (cell_meta or {}).get(tc_id)
                    if meta is not None:
                        is_ok = bool(meta.get("ok", True))
                        duration = float(meta.get("duration_s", 0.0))
                    else:
                        is_err = (
                            "[stderr]" in raw_out or raw_out.startswith(("[error]", "[aborted", "[interrupted"))
                        )
                        is_ok = not is_err
                        duration = 0.0
                    cell_res = CellResult(
                        ok=is_ok,
                        stdout="" if not is_ok else raw_out,
                        stderr=raw_out if not is_ok else "",
                        result=None,
                    )
                    cell_history.append((code, cell_res, duration))
                    if verbose:
                        cell_group.flush()
                        _render_tool_call(code)
                        _render_tool_result(cell_res)
                    else:
                        cell_group.add(len(cell_history), code, cell_res, duration)
            yield None
    finally:
        cell_group.flush()


def _replay_session(
    messages: list[dict[str, Any]],
    cell_history: list[tuple[str, CellResult, float]],
    *,
    verbose: bool = False,
    cell_meta: dict[str, dict[str, Any]] | None = None,
    steering_indices: set[int] | None = None,
) -> None:
    """Replay a resumed session's full conversation and tool cells into the terminal."""
    for _ in _replay_chunks(
        messages,
        cell_history,
        verbose=verbose,
        cell_meta=cell_meta,
        steering_indices=steering_indices,
    ):
        pass


async def _areplay_session(
    messages: list[dict[str, Any]],
    cell_history: list[tuple[str, CellResult, float]],
    *,
    verbose: bool = False,
    cell_meta: dict[str, dict[str, Any]] | None = None,
    steering_indices: set[int] | None = None,
) -> None:
    """Async replay for the dock: render in slices, yielding to the loop between.

    Each slice renders up to ``_REPLAY_CHUNK_MESSAGES`` messages or
    ``_REPLAY_CHUNK_SECONDS`` of wall time, then sleeps 0 so input, paint, and
    the dock tick stay responsive while a long session restores.
    """
    chunks = _replay_chunks(
        messages,
        cell_history,
        verbose=verbose,
        cell_meta=cell_meta,
        steering_indices=steering_indices,
    )
    slice_start = time.monotonic()
    slice_count = 0
    for _ in chunks:
        slice_count += 1
        if slice_count >= _REPLAY_CHUNK_MESSAGES or (time.monotonic() - slice_start) >= _REPLAY_CHUNK_SECONDS:
            await asyncio.sleep(0)
            slice_start = time.monotonic()
            slice_count = 0
