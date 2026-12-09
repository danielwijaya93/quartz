"""Scrollback output for the inline Textual dock.

Textual paints its inline region at the bottom of the terminal and captures
``sys.stdout`` while it runs. Agent output has to land in the terminal's real
scrollback above that region, so this module renders Rich objects to ANSI and
writes them just before the next frame: move to the region's top row, erase the
region, write the text, then let the compositor repaint the dock below it.
"""

from __future__ import annotations

import contextlib
import io
import logging
import threading
from collections import deque
from dataclasses import dataclass
from typing import Any, cast

from rich.console import Console

from quartz.tui.palette import active_palette, rich_theme
from quartz.tui.textual_support import terminal_size

logger = logging.getLogger(__name__)

_MAX_SCROLLBACK_ENTRIES = 500


@dataclass(frozen=True, slots=True)
class _RenderableEntry:
    objects: tuple[Any, ...]
    leading_newline: bool
    kwargs: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _RawEntry:
    text: str


type _ScrollbackEntry = _RenderableEntry | _RawEntry


def render_to_ansi(*objects: Any, width: int, leading_newline: bool = False, **kwargs: Any) -> str:
    """Render Rich object(s) to an ANSI string at ``width`` columns."""
    buf = io.StringIO()
    offscreen = Console(
        file=buf,
        width=width,
        height=25,
        force_terminal=True,
        color_system="truecolor",
        legacy_windows=False,
        theme=rich_theme(active_palette()),
    )
    offscreen.print(*objects, **kwargs)
    raw = buf.getvalue()
    if leading_newline:
        raw = "\n" + raw
    return raw


class ScrollbackOutput:
    """Mixin that teaches an inline Textual app to print above its own region."""

    _pending_output: list[str]
    _pending_lock: threading.Lock
    _scrollback_history: deque[_ScrollbackEntry]
    _app_thread: int | None
    _previous_cursor_position: Any
    _painted_width: int | None
    _driver: Any
    refresh: Any
    call_from_thread: Any
    is_running: bool
    size: Any

    def _history_buffer(self) -> deque[_ScrollbackEntry]:
        buf = getattr(self, "_scrollback_history", None)
        if buf is None:
            buf = deque(maxlen=_MAX_SCROLLBACK_ENTRIES)
            self._scrollback_history = buf
        return buf

    # -- app hooks --------------------------------------------------------
    def _on_app_thread(self) -> bool:
        return self._app_thread is not None and threading.get_ident() == self._app_thread

    def _request_paint(self) -> None:
        if self._on_app_thread():
            self.refresh()  # type: ignore[attr-defined]
            return
        try:
            self.call_from_thread(self.refresh)  # type: ignore[attr-defined]
        except Exception:
            logger.debug("Dock paint request dropped (app not running)", exc_info=True)

    def _queue_output(self, text: str, entry: _ScrollbackEntry | None = None) -> None:
        if not text:
            return
        with self._pending_lock:
            if entry is not None:
                self._history_buffer().append(entry)
            self._pending_output.append(text)
        self._request_paint()

    def _flush_pending_above(self) -> None:
        with self._pending_lock:
            body = "".join(self._pending_output)
            self._pending_output.clear()
        driver = getattr(self, "_driver", None)
        if not body or driver is None:
            return
        _prev_x, prev_y = self._previous_cursor_position
        sequence = "\r"
        if prev_y:
            sequence += f"\x1b[{prev_y}A"
        sequence += "\x1b[J"
        sequence += body
        if not body.endswith("\n"):
            sequence += "\n"
        driver.write(sequence)
        driver.flush()
        from textual.geometry import Offset

        self._previous_cursor_position = Offset(0, 0)

    def _frame_matches_terminal(self, screen: Any) -> bool:
        """Whether the composited frame is the width the pty actually has.

        After SIGWINCH the app keeps painting at the old width until the resize
        event is processed. A frame wider than the terminal wraps into extra
        rows, and those rows are never erased again: they surface later as stale
        copies of the dock, which is exactly what a shrunk (e.g. phone) terminal
        showed. Dropping such a frame costs one repaint; painting it corrupts the
        screen until the next resize.
        """
        driver = getattr(self, "_driver", None)
        if driver is None or not getattr(driver, "is_inline", False):
            return True
        try:
            columns, _ = terminal_size()
            return screen.outer_size.width == columns
        except Exception:
            logger.debug("Could not compare frame width to terminal", exc_info=True)
            return True

    def _display(self, screen: Any, renderable: Any) -> None:
        if renderable is not None and not self._frame_matches_terminal(screen):
            return
        if (
            self._pending_output
            and getattr(self, "_driver", None) is not None
            and renderable is not None
            and getattr(self._driver, "is_inline", False)
        ):
            self._flush_pending_above()
        cast(Any, super())._display(screen, renderable)
        if renderable is not None:
            self._painted_width = screen.outer_size.width

    def rebuild_scrollback_for_width(self, columns: int) -> bool:
        """Clear and re-render scrollback at ``columns`` when the terminal width changes.

        Trying to step back over terminal-reflowed rows above the dock is
        inherently fragile: terminals disagree on trailing-space wrapping and
        reflow behavior, and overshooting erases the transcript. Clearing the
        viewport + scrollback and re-rendering the buffered Rich blocks at the
        new width avoids cursor-position guesswork and re-wraps markdown,
        tables, and panels cleanly for desktop and mobile widths alike.
        """
        driver = getattr(self, "_driver", None)
        painted_width = getattr(self, "_painted_width", None)
        if driver is None or painted_width is None or not getattr(driver, "is_inline", False):
            return False
        if columns <= 0 or painted_width == columns:
            return False

        with self._pending_lock:
            entries = list(self._history_buffer())
            self._pending_output.clear()

        render_width = max(20, columns)
        chunks: list[str] = []
        for entry in entries:
            if isinstance(entry, _RenderableEntry):
                chunks.append(
                    render_to_ansi(
                        *entry.objects,
                        width=render_width,
                        leading_newline=entry.leading_newline,
                        **entry.kwargs,
                    )
                )
            else:
                chunks.append(entry.text)

        body = "".join(chunks)
        if body and not body.endswith("\n"):
            body += "\n"

        with contextlib.suppress(Exception):
            driver.write("\x1b[3J\x1b[2J\x1b[H" + body)
            driver.flush()

        from textual.geometry import Offset

        # The clear above moved the cursor to the top of the viewport and the
        # rebuilt transcript ends there; it is no longer at the dock's old
        # cursor offset. Reset Textual's bookkeeping to match: the next frame
        # must paint from here, not step back by the stale offset (which
        # strands a copy of the dock above the live region). Also clear the
        # previous inline height so the shrink path below the new transcript
        # is re-armed for the repainted dock.
        self._previous_cursor_position = Offset(0, 0)
        self._previous_inline_height = None
        self._painted_width = columns
        return True

    def _print(self, text: str, stderr: bool = False) -> None:
        """Route captured stdout/stderr writes into scrollback, like patch_stdout did."""
        driver = getattr(self, "_driver", None)
        if driver is not None and getattr(driver, "is_inline", False):
            normalized = text if text.endswith("\n") else text + "\n"
            self._queue_output(normalized, entry=_RawEntry(text=normalized))
            return
        cast(Any, super())._print(text, stderr=stderr)

    # -- dock API ---------------------------------------------------------
    @property
    def terminal_width(self) -> int:
        try:
            if self.is_running:  # type: ignore[attr-defined]
                return max(20, int(self.size.width))  # type: ignore[attr-defined]
        except Exception:
            logger.debug("Failed to query dock width", exc_info=True)
        return max(20, terminal_size()[0])

    def emit_renderable(self, *objects: Any, leading_newline: bool = False, **kwargs: Any) -> None:
        """Render Rich object(s) offscreen and queue them for the scrollback."""
        text = render_to_ansi(
            *objects,
            width=self.terminal_width,
            leading_newline=leading_newline,
            **kwargs,
        )
        entry = _RenderableEntry(objects=objects, leading_newline=leading_newline, kwargs=dict(kwargs))
        self._queue_output(text, entry=entry)
