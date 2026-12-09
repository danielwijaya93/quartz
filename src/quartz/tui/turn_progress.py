"""Live turn progress tracking and grouped cell summary buffering for the TUI."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from rich.console import Console, Group
from rich.text import Text

from quartz.kernel.intent import describe_cell_intent
from quartz.tui.palette import active_palette

if TYPE_CHECKING:
    from quartz.kernel.client import CellResult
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
        self.step_history: list[tuple[str, Any]] = []
        self.thinking_intervals: list[float] = []
        self.active_thinking_start: float | None = None
        self.active_tool_code: str | None = None
        self.active_tool_start: float | None = None
        self.tool_entries: list[tuple[int, str, CellResult, float]] = []
        self.steering_messages: list[str] = []
        self._committed = False
        self.todos: list[dict[str, str]] = []
        self.plan_confirmed: bool = False

        if not self.plain_output and not self.verbose:
            self.printer.before_print = self._before_print
            self.printer.after_print = self._after_print

    def _before_print(self) -> None:
        pass

    def _after_print(self) -> None:
        with self.lock:
            if not self.plain_output and not self.verbose and not self._committed:
                self._render_current()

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
            format_aggregated_cell_summary,
            render_todo_panel,
        )

        items: list[Any] = []
        total_thought = sum(self.thinking_intervals)
        if total_thought > 0:
            items.append(Text(f"Thought for {_fmt_thought_duration(total_thought)}", style="dim"))
        if self.tool_entries:
            items.append(format_aggregated_cell_summary(list(self.tool_entries)))

        if self.active_thinking_start is not None:
            elapsed = time.monotonic() - self.active_thinking_start
            items.append(Text(f"{_spinner_frame(elapsed)} Thinking... {_fmt_stopwatch(elapsed)}", style="dim"))
        elif self.active_tool_code is not None:
            elapsed_tool = time.monotonic() - self.active_tool_start if self.active_tool_start is not None else 0.0
            action = describe_cell_intent(self.active_tool_code) if self.active_tool_code else "Run Python"
            items.append(Text(f"{_spinner_frame(elapsed_tool)} {action}... {_fmt_stopwatch(elapsed_tool)}", style="dim"))

        if self.todos and self.plan_confirmed:
            footer, *todo_lines = render_todo_panel(self.todos)
            items.append(footer)
            items.extend(todo_lines)

        for s_msg in self.steering_messages:
            preview = s_msg[:60] + ("..." if len(s_msg) > 60 else "")
            items.append(Text(f"[steering · pending] {preview}", style=active_palette().accent))

        return Group(*items)

    def set_todos(self, todos: list[dict[str, str]], *, plan_confirmed: bool = False) -> None:
        """Store the todo state and re-render the live dock.

        Unconfirmed lists are exploration working sets: stored (for
        compaction context) but never pinned or counted.
        """
        if self.plain_output or self.verbose:
            return
        with self.lock:
            self.todos = [dict(item) for item in todos]
            self.plan_confirmed = plan_confirmed
            self._render_current()

    def tick(self) -> None:
        if self.plain_output or self.verbose:
            return
        with self.lock:
            if self._committed:
                return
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
            self.plan_confirmed = False
            self.steering_messages.clear()
            if self._live_renderer is not None:
                self._live_renderer(None)
            if self.printer.before_print == self._before_print:
                self.printer.before_print = None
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
            if self.active_thinking_start is None:
                return None
            elapsed = time.monotonic() - self.active_thinking_start
            self.active_thinking_start = None
            self.thinking_intervals.append(elapsed)
            self.step_history.append(("thought", elapsed))
            self._render_current()
            return elapsed

    def start_tool(self, code: str) -> None:
        if self.plain_output or self.verbose:
            return
        with self.lock:
            if self.active_thinking_start is not None:
                elapsed = time.monotonic() - self.active_thinking_start
                self.active_thinking_start = None
                self.thinking_intervals.append(elapsed)
                self.step_history.append(("thought", elapsed))
            self.active_tool_code = code
            self.active_tool_start = time.monotonic()
            self._render_current()

    def add_tool_result(self, index: int, code: str, res: CellResult, duration: float) -> None:
        if self.plain_output or self.verbose:
            return
        with self.lock:
            if self.active_thinking_start is not None:
                elapsed = time.monotonic() - self.active_thinking_start
                self.active_thinking_start = None
                self.thinking_intervals.append(elapsed)
                self.step_history.append(("thought", elapsed))
            self.active_tool_code = None
            self.active_tool_start = None
            entry = (index, code, res, duration)
            self.tool_entries.append(entry)
            self.step_history.append(("tool", entry))
            self._render_current()

    def commit(self) -> None:
        """Append the turn's single aggregated block to scrollback (idempotent).

        Folds any still-open thinking interval, then emits one block: the
        total thought line plus the whole-turn aggregated tool summary.
        Repeated calls are no-ops. The live dock is cleared by `close()`,
        not here, so a dock-owned tracker keeps showing the snapshot until
        the dock tears it down.
        """
        from quartz.tui.render import _fmt_thought_duration, format_aggregated_cell_summary

        if self.plain_output:
            return
        with self.lock:
            if self._committed:
                return
            if self.active_thinking_start is not None:
                elapsed = time.monotonic() - self.active_thinking_start
                self.active_thinking_start = None
                self.thinking_intervals.append(elapsed)
            self.active_tool_code = None
            self.active_tool_start = None
            self._committed = True
            total_thought = sum(self.thinking_intervals)
            thought_block: Text | None = None
            if total_thought > 0:
                thought_block = Text(f"Thought for {_fmt_thought_duration(total_thought)}", style="dim")
            if thought_block is not None and self.tool_entries:
                self.printer.block(Group(thought_block, format_aggregated_cell_summary(list(self.tool_entries))))
            elif thought_block is not None:
                self.printer.block(thought_block)
            elif self.tool_entries:
                self.printer.block(format_aggregated_cell_summary(list(self.tool_entries)))

    def flush(self) -> None:
        """Compatibility alias: refresh the live snapshot, never commit.

        Mid-turn callers (narration, notices, steering) used to flush —
        i.e. permanently print — buffered windows. Under the snapshot
        model that must not happen; only `commit()` (turn end) prints.
        """
        self.refresh()
