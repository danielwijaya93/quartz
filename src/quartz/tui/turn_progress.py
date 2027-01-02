"""Live turn progress tracking and grouped cell summary buffering for the TUI."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from rich.console import Console, Group
from rich.text import Text

from quartz.core.cell_summary import describe_cell_intent
from quartz.tui.palette import active_palette

if TYPE_CHECKING:
    from quartz.core.events import CellResult
    from quartz.tui.render import BlockPrinter


class CellGroupBuffer:
    """Buffers consecutive ipython cell results and flushes them as one summary block."""

    def __init__(self, max_group_size: int = 5) -> None:
        self.entries: list[tuple[int, str, CellResult, float]] = []
        self.max_group_size = max_group_size

    def add(self, index: int, code: str, res: CellResult, duration: float) -> None:
        # `max_group_size` is retained for call-site compatibility but no
        # longer auto-flushes: a replay run aggregates as one block at the
        # next boundary instead of chunking every five cells.
        self.entries.append((index, code, res, duration))

    def flush(self) -> None:
        if not self.entries:
            return
        from quartz.tui.render import _active_printer, format_grouped_cell_summary

        group = format_grouped_cell_summary(self.entries)
        self.entries.clear()
        _active_printer().block(group)


class TurnProgressTracker:
    """Whole-turn progress state, its live snapshot, and its one commit.

    State (all thought intervals, all tool entries, the active spinner op,
    the todo list) is kept whole for the turn. The live dock renders a
    pure snapshot of that state — one rolling thought total, one rolling
    aggregated tool summary, spinner, pinned todo — so it replaces itself
    instead of growing. `commit()` appends exactly one aggregated block
    to scrollback at turn end; narration and notices never commit.
    """

    def __init__(
        self,
        target_console: Console,
        target_printer: BlockPrinter,
        *,
        chunk_size: int = 5,
        verbose: bool = False,
        plain_output: bool = False,
        live_renderer: Callable[[Group | None], None] | None = None,
    ) -> None:
        from quartz.tui.render import get_active_dock

        self.console = target_console
        self.printer = target_printer
        self.chunk_size = chunk_size
        self.verbose = verbose
        self.plain_output = plain_output
        self.lock = threading.RLock()

        if live_renderer is None:
            dock = get_active_dock()
            if dock is not None:
                live_renderer = dock.set_live_renderable
        self._live_renderer = live_renderer
        self.thinking_intervals: list[float] = []
        self.active_thinking_start: float | None = None
        self.active_status_label: str | None = None
        self.active_status_start: float | None = None
        self._streaming_preview_override: str | None = ""
        self.streaming_preview_lines: tuple[str, ...] = ()
        self.active_tool_code: str | None = None
        self.active_tool_start: float | None = None
        self._active_tool_intent: str | None = None
        self.tool_entries: list[tuple[int, str, CellResult, float]] = []
        self._cached_summary: Group | None = None
        self.steering_messages: list[str] = []
        self._committed = False
        self.todos: list[dict[str, str]] = []
        self._cached_todo_panel: list[Text] | None = None

        if not self.plain_output and not self.verbose:
            self.printer.after_print = self._after_print

    @property
    def streaming_preview(self) -> str:
        if self._streaming_preview_override is not None:
            return self._streaming_preview_override
        return "\n".join(self.streaming_preview_lines)

    @streaming_preview.setter
    def streaming_preview(self, text: str) -> None:
        self._streaming_preview_override = text
        self.streaming_preview_lines = tuple(text.splitlines()[-12:]) if text else ()

    def _after_print(self) -> None:
        with self.lock:
            if not self.plain_output and not self.verbose and not self._committed:
                self._render_current()

    def _finish_active_thinking(self) -> float | None:
        if self.active_thinking_start is None:
            return None
        elapsed = time.monotonic() - self.active_thinking_start
        self.active_thinking_start = None
        self.thinking_intervals.append(elapsed)
        return elapsed

    def _get_summary(self) -> Group:
        if self._cached_summary is None:
            from quartz.tui.render import format_aggregated_cell_summary

            self._cached_summary = format_aggregated_cell_summary(list(self.tool_entries))
        return self._cached_summary

    def _get_todo_panel(self) -> list[Text]:
        if self._cached_todo_panel is None:
            from quartz.tui.render import render_todo_panel

            self._cached_todo_panel = render_todo_panel(self.todos)
        return self._cached_todo_panel

    def refresh(self) -> None:
        """Re-render the live snapshot from whole-turn state (never commits)."""
        with self.lock:
            if self._committed:
                return
            self._render_current()

    def _render_current(self) -> None:
        if self.plain_output or self.verbose or self._live_renderer is None:
            return
        group = self._render_group()
        self._live_renderer(group if group.renderables else None)

    def _render_group(self) -> Group:
        from quartz.tui.render import (
            _fmt_stopwatch,
            _fmt_thought_duration,
            _spinner_frame,
        )

        items: list[Any] = []
        total_thought = sum(self.thinking_intervals)
        if total_thought > 0:
            items.append(Text(f"Thought for {_fmt_thought_duration(total_thought)}", style="dim"))
        if self.tool_entries:
            items.append(self._get_summary())

        if self.active_status_label:
            elapsed_s = time.monotonic() - self.active_status_start if self.active_status_start is not None else 0.0
            spinner = Text()
            spinner.append(f"{_spinner_frame(elapsed_s)} ", style=active_palette().warning)
            spinner.append(self.active_status_label, style="dim")
            items.append(spinner)
        elif self.active_thinking_start is not None:
            elapsed = time.monotonic() - self.active_thinking_start
            spinner = Text()
            spinner.append(f"{_spinner_frame(elapsed)} ", style=active_palette().accent)
            spinner.append(f"Thinking... {_fmt_stopwatch(elapsed)}", style="dim")
            items.append(spinner)
        elif self.active_tool_code is not None:
            elapsed_tool = time.monotonic() - self.active_tool_start if self.active_tool_start is not None else 0.0
            action = self._active_tool_intent or "Run Python"
            spinner = Text()
            spinner.append(f"{_spinner_frame(elapsed_tool)} ", style=active_palette().accent)
            spinner.append(f"{action}... {_fmt_stopwatch(elapsed_tool)}", style="dim")
            items.append(spinner)

        if self.streaming_preview_lines:
            items.append(Text("\n".join(self.streaming_preview_lines)))

        for s_msg in self.steering_messages:
            preview = s_msg[:60] + ("..." if len(s_msg) > 60 else "")
            items.append(Text(f"[steering · pending] {preview}", style=active_palette().accent))

        if self.todos:
            items.extend(self._get_todo_panel())

        return Group(*items)

    def set_todos(self, todos: list[dict[str, str]]) -> None:
        """Store the todo list and re-render the live dock."""
        if self.plain_output or self.verbose:
            return
        with self.lock:
            self.todos = [dict(item) for item in todos]
            self._cached_todo_panel = None
            self._render_current()

    def tick(self) -> None:
        if self.plain_output or self.verbose:
            return
        with self.lock:
            if self._committed or (
                self.active_thinking_start is None
                and self.active_tool_code is None
                and self.active_status_label is None
            ):
                return
            self._render_current()

    def set_status_label(self, label: str | None) -> None:
        """Display a transient status string (e.g. 429 retry backoff) in the live dock."""
        if self.plain_output or self.verbose:
            return
        with self.lock:
            cleaned = label.strip() if isinstance(label, str) and label.strip() else None
            if cleaned == self.active_status_label:
                return
            self.active_status_label = cleaned
            self.active_status_start = time.monotonic() if cleaned is not None else None
            self._render_current()

    def set_streaming_preview(self, text: str, *, clear_status: bool = False) -> None:
        """Show the currently incomplete Markdown block live until it commits to scrollback."""
        if self.plain_output or self.verbose:
            return
        with self.lock:
            changed = False
            if clear_status and self.active_status_label is not None:
                self.active_status_label = None
                self.active_status_start = None
                changed = True
            if text != self._streaming_preview_override:
                self._streaming_preview_override = text
                self.streaming_preview_lines = tuple(text.splitlines()[-12:]) if text else ()
                changed = True
            if changed:
                self._render_current()

    def set_streaming_preview_lines(
        self,
        lines: Sequence[str],
        *,
        clear_status: bool = False,
    ) -> None:
        """Update the live preview tail lines (optionally clearing status) in one invalidation."""
        if self.plain_output or self.verbose:
            return
        new_lines = tuple(lines)
        with self.lock:
            changed = False
            if clear_status and self.active_status_label is not None:
                self.active_status_label = None
                self.active_status_start = None
                changed = True
            if new_lines != self.streaming_preview_lines or self._streaming_preview_override is not None:
                self.streaming_preview_lines = new_lines
                self._streaming_preview_override = None
                changed = True
            if changed:
                self._render_current()

    def add_steering_message(self, text: str) -> None:
        if self.plain_output or self.verbose:
            return
        with self.lock:
            self.steering_messages.append(text)
            self._render_current()

    def clear_steering_messages(self) -> None:
        if self.plain_output or self.verbose:
            return
        with self.lock:
            self.steering_messages.clear()
            self._render_current()

    def close(self) -> None:
        self.commit()
        with self.lock:
            self.todos = []
            self._cached_todo_panel = None
            self.active_status_label = None
            self.active_status_start = None
            self._streaming_preview_override = ""
            self.streaming_preview_lines = ()
            self.steering_messages.clear()
            if self._live_renderer is not None:
                self._live_renderer(None)
            if self.printer.after_print == self._after_print:
                self.printer.after_print = None

    def start_thinking(self) -> None:
        if self.plain_output or self.verbose:
            return
        with self.lock:
            if self.active_thinking_start is not None:
                return
            self.active_thinking_start = time.monotonic()
            self._render_current()

    def stop_thinking(self) -> float | None:
        if self.plain_output or self.verbose:
            return None
        with self.lock:
            elapsed = self._finish_active_thinking()
            if elapsed is None:
                return None
            self._render_current()
            return elapsed

    def start_tool(self, code: str) -> None:
        if self.plain_output or self.verbose:
            return
        with self.lock:
            self._finish_active_thinking()
            self.active_tool_code = code
            self.active_tool_start = time.monotonic()
            self._active_tool_intent = describe_cell_intent(code) if code else "Run Python"
            self._render_current()

    def add_tool_result(self, index: int, code: str, res: CellResult, duration: float) -> None:
        if self.plain_output or self.verbose:
            return
        with self.lock:
            self._finish_active_thinking()
            self.active_tool_code = None
            self.active_tool_start = None
            self._active_tool_intent = None
            self.tool_entries.append((index, code, res, duration))
            self._cached_summary = None
            self._render_current()

    def commit(self) -> None:
        """Append the turn's single aggregated block to scrollback (idempotent).

        Folds any still-open thinking interval, then emits one block: the
        total thought line plus the whole-turn aggregated tool summary.
        Repeated calls are no-ops. The live dock is cleared by `close()`,
        not here, so a dock-owned tracker keeps showing the snapshot until
        the dock tears it down.
        """
        from quartz.tui.render import _fmt_thought_duration

        if self.plain_output or self.verbose:
            return
        with self.lock:
            if self._committed:
                return
            self._finish_active_thinking()
            self.active_tool_code = None
            self.active_tool_start = None
            self._active_tool_intent = None
            self._committed = True
            total_thought = sum(self.thinking_intervals)
            thought_block: Text | None = None
            if total_thought > 0:
                thought_block = Text(f"Thought for {_fmt_thought_duration(total_thought)}", style="dim")
            if thought_block is not None and self.tool_entries:
                self.printer.block(Group(thought_block, self._get_summary()))
            elif thought_block is not None:
                self.printer.block(thought_block)
            elif self.tool_entries:
                self.printer.block(self._get_summary())

    def flush(self) -> None:
        """Compatibility alias: refresh the live snapshot, never commit.

        Mid-turn callers (narration, notices, steering) used to flush —
        i.e. permanently print — buffered windows. Under the snapshot
        model that must not happen; only `commit()` (turn end) prints.
        """
        self.refresh()
