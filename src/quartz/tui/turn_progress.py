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
    """Tracks and renders in-progress thinking and tool execution.

    Buffered cells commit as one aggregated block at flush boundaries; the
    live view mirrors that aggregation and pins the todo list below it.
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
        self._flushed = False
        self._printed_entries = 0
        self._printed_thought_s = 0.0
        self.todos: list[dict[str, str]] = []
        self._todo_dirty = False

        if not self.plain_output and not self.verbose:
            self.printer.before_print = self._before_print
            self.printer.after_print = self._after_print

    def _before_print(self) -> None:
        pass

    def _after_print(self) -> None:
        with self.lock:
            if (
                not self.plain_output
                and not self.verbose
                and not self._flushed
                and (
                    self.active_thinking_start is not None
                    or self.active_tool_code is not None
                    or self.steering_messages
                    or self._has_unflushed()
                    or self._todo_dirty
                )
            ):
                self._render_current()

    def _has_unflushed(self) -> bool:
        return len(self.tool_entries) != self._printed_entries or sum(self.thinking_intervals) != self._printed_thought_s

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
        unprinted_thought = sum(self.thinking_intervals) - self._printed_thought_s
        if unprinted_thought > 0:
            items.append(Text(f"Thought for {_fmt_thought_duration(unprinted_thought)}", style="dim"))
        if len(self.tool_entries) > self._printed_entries:
            window = self.tool_entries[self._printed_entries:]
            items.append(format_aggregated_cell_summary(window))

        if self.active_thinking_start is not None:
            elapsed = time.monotonic() - self.active_thinking_start
            items.append(Text(f"{_spinner_frame(elapsed)} Thinking... {_fmt_stopwatch(elapsed)}", style="dim"))
        elif self.active_tool_code is not None:
            elapsed_tool = time.monotonic() - self.active_tool_start if self.active_tool_start is not None else 0.0
            action = describe_cell_intent(self.active_tool_code) if self.active_tool_code else "Run Python"
            items.append(Text(f"{_spinner_frame(elapsed_tool)} {action}... {_fmt_stopwatch(elapsed_tool)}", style="dim"))

        if self.todos:
            footer, *todo_lines = render_todo_panel(self.todos)
            items.append(footer)
            items.extend(todo_lines)

        for s_msg in self.steering_messages:
            preview = s_msg[:60] + ("..." if len(s_msg) > 60 else "")
            items.append(Text(f"[steering · pending] {preview}", style=active_palette().accent))

        return Group(*items)

    def set_todos(self, todos: list[dict[str, str]]) -> None:
        """Replace the pinned task list and re-render the live dock."""
        if self.plain_output or self.verbose:
            return
        with self.lock:
            self.todos = [dict(item) for item in todos]
            self._todo_dirty = True
            self._flushed = False
            self._render_current()

    def tick(self) -> None:
        if self.plain_output or self.verbose:
            return
        with self.lock:
            if (
                self.active_thinking_start is not None
                or self.active_tool_code is not None
                or self.steering_messages
                or self._has_unflushed()
                or self._todo_dirty
            ):
                self._render_current()

    def add_steering_message(self, text: str) -> None:
        if self.plain_output or self.verbose:
            return
        with self.lock:
            self.steering_messages.append(text)
            self._flushed = False
            self._render_current()

    def clear_steering_messages(self) -> None:
        if self.plain_output or self.verbose:
            return
        with self.lock:
            self.steering_messages.clear()
            self._render_current()

    def close(self) -> None:
        self.flush()
        with self.lock:
            self.todos = []
            self._todo_dirty = False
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
            self._flushed = False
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
            self._flushed = False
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
            self._flushed = False
            self._render_current()

    def _flush_chunk(self) -> None:
        """Commit buffered activity to the transcript as one aggregated block.

        Called at narration/compaction/turn boundaries (the former name is
        kept). Only entries not already printed are emitted, so repeated
        flushes across a long turn never duplicate a summary block.
        """
        from quartz.tui.render import _fmt_thought_duration, format_aggregated_cell_summary

        if self._live_renderer is not None and not self.todos:
            self._live_renderer(None)

        total_thought = sum(self.thinking_intervals)
        unprinted_thought = total_thought - self._printed_thought_s
        pending = list(self.tool_entries[self._printed_entries:])
        self._printed_thought_s = total_thought
        self._printed_entries = len(self.tool_entries)
        self._flushed = True

        thought_block: Text | None = None
        if unprinted_thought > 0:
            thought_block = Text(f"Thought for {_fmt_thought_duration(unprinted_thought)}", style="dim")
        if thought_block is not None and pending:
            self.printer.block(Group(thought_block, format_aggregated_cell_summary(pending)))
        elif thought_block is not None:
            self.printer.block(thought_block)
        elif pending:
            self.printer.block(format_aggregated_cell_summary(pending))

        if (self.steering_messages or self.todos) and not self.plain_output and not self.verbose:
            self._flushed = False
            self._render_current()

    def flush(self) -> None:
        if self.plain_output:
            return
        with self.lock:
            if self._flushed:
                return
            if self.active_thinking_start is not None:
                elapsed = time.monotonic() - self.active_thinking_start
                self.active_thinking_start = None
                self.thinking_intervals.append(elapsed)
            self.active_tool_code = None
            self.active_tool_start = None
            self._flush_chunk()
