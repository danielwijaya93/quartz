"""Input, completion, history, and submit-flow mixin for NativeDock."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, cast

from rich.text import Text

from quartz.tui.completion import CompletionEngine
from quartz.tui.dock_completions import CompletionDebouncer, CompletionPopup, is_completion_trigger
from quartz.tui.dock_history import HistoryNavigator
from quartz.tui.dock_turn import run_shell_command_async, run_slash_command_async
from quartz.tui.input_actions import (
    CtrlCAction,
    CtrlDAction,
    EnterAction,
    EscapeAction,
    InputContext,
    SubmitAction,
    decide_ctrl_c,
    decide_ctrl_d,
    decide_enter,
    decide_escape,
    decide_submit,
)
from quartz.tui.native_renderer import CommandOutputWindow

if TYPE_CHECKING:
    from quartz.tui.dock_turn import DockHost
    from quartz.tui.native_editor import TextBuffer
    from quartz.tui.native_renderer import DockFrame


class DockInputFlowMixin:
    """Completions, history navigation, key actions, and prompt submission."""

    if TYPE_CHECKING:
        _lock: threading.RLock
        _loop: asyncio.AbstractEventLoop | None
        _completions: CompletionPopup
        _completion_debouncer: CompletionDebouncer
        _engine: CompletionEngine
        _history: HistoryNavigator
        _replaying: bool
        _replay_buffer: list[str]
        _submit_mode: str
        _steering_queue: asyncio.Queue[str] | None
        _active_tracker: Any
        _queued_prompts: list[str]
        _command_output: list[Any] | None
        _command_output_scroll_offset: int
        _last_frame: DockFrame | None

        def render_frame(self) -> Any: ...

        @property
        def terminal_width(self) -> int: ...
        @property
        def input(self) -> TextBuffer: ...
        @property
        def is_turn_running(self) -> bool: ...
        @property
        def modal_open(self) -> bool: ...
        def _invalidate(self) -> None: ...
        def abort_turn(self) -> None: ...
        def exit(self, result: Any = None, return_code: int = 0, message: Any = None) -> None: ...
        def _launch_worker(self, fn: Callable[[], Awaitable[None] | None]) -> None: ...
        def _launch_immediate(self, fn: Callable[[], Awaitable[None] | None]) -> None: ...
        def _handle_submitted_idle(self, text: str) -> Awaitable[None]: ...
        def _printer(self) -> Any: ...

    # ------------------------------------------------------------------
    # Completions & history
    # ------------------------------------------------------------------

    def _text_before_cursor(self) -> str:
        return self.input.text_before_cursor()

    def _refresh_completions(self, *, immediate: bool = False) -> None:
        if self.modal_open or self._completions.is_suppressed():
            self._close_completions()
            return
        before = self._text_before_cursor()
        if not is_completion_trigger(before):
            self._close_completions()
            return
        debouncer = getattr(self, "_completion_debouncer", None)
        if debouncer is None:
            self._run_completion_query()
            return
        debouncer.schedule(
            self._run_completion_query,
            loop=getattr(self, "_loop", None),
            immediate=immediate,
        )

    def _ensure_completion_ready_hook(self) -> None:
        loop = getattr(self, "_loop", None)
        if loop is None or loop.is_closed():
            return
        setter = getattr(self._engine, "set_on_ready", None)
        if not callable(setter) or getattr(self, "_completion_hook_engine", None) is self._engine:
            return
        self._completion_hook_engine = self._engine

        def _on_ready() -> None:
            cur_loop = getattr(self, "_loop", None)
            if cur_loop is not None and not cur_loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    cur_loop.call_soon_threadsafe(self._run_completion_query)

        setter(_on_ready)

    def _run_completion_query(self) -> None:
        if self.modal_open or self._completions.is_suppressed():
            self._close_completions()
            return
        before = self._text_before_cursor()
        if not is_completion_trigger(before):
            self._close_completions()
            return
        self._ensure_completion_ready_hook()
        self._completions.update(before, self._engine.complete(before))
        self._paint_completions()

    def _flush_completions(self) -> None:
        debouncer = getattr(self, "_completion_debouncer", None)
        if debouncer is not None:
            debouncer.flush()

    def _paint_completions(self) -> None:
        self._invalidate()

    def completions_visible(self) -> bool:
        return self._completions.visible

    def cycle_completion(self, delta: int) -> None:
        self._completions.cycle(delta)
        self._paint_completions()

    def _close_completions(self) -> None:
        debouncer = getattr(self, "_completion_debouncer", None)
        if debouncer is not None:
            debouncer.cancel()
        self._completions.close()
        self._invalidate()

    def apply_completion(self) -> None:
        self._flush_completions()
        completion = self._completions.accepted
        if completion is None:
            return
        # Recompute the prefix: the cursor may have moved since the popup opened.
        end = len(self._text_before_cursor())
        if completion.start > end:
            return
        self._completions.suppress()
        start_loc = cast(Any, self.input.document).get_location_from_index(completion.start)
        end_loc = cast(Any, self.input.document).get_location_from_index(end)
        self.input.replace(completion.value, start_loc, end_loc)
        new_cursor = completion.start + len(completion.value)
        self.input.move_cursor(cast(Any, self.input.document).get_location_from_index(new_cursor))
        self._close_completions()

    def history_prev(self) -> bool:
        entry = self._history.prev(self.input.text)
        if entry is None:
            return False
        self._load_history_entry(entry)
        return True

    def history_next(self) -> bool:
        entry = self._history.next()
        if entry is None:
            return False
        self._load_history_entry(entry)
        return True

    def _load_history_entry(self, text: str) -> None:
        self.input.load_text(text)
        self.input.move_cursor(cast(Any, self.input.document).end)
        self._close_completions()

    # ------------------------------------------------------------------
    # Input actions & turn execution
    # ------------------------------------------------------------------

    @property
    def has_command_output(self) -> bool:
        with self._lock:
            return bool(getattr(self, "_command_output", None))

    def set_command_output(self, items: list[Any] | None) -> None:
        with self._lock:
            self._command_output = list(items) if items else None
            # Every new pane starts at the top; window geometry is derived by
            # the next compose_frame/render_frame call.
            self._command_output_scroll_offset = 0
            self._last_frame = None
        self._invalidate()

    def scroll_command_output(self, key: str) -> bool:
        """Scroll the transient command-output pane for a navigation key.

        Returns ``True`` when *key* was consumed by the pane (even at a
        bound, so ``↑`` at the top does not fall through to history). The
        derived frame window is refreshed through ``render_frame`` first -- the
        output may be new, or the terminal may have resized/rewrapped since
        the last paint -- and the offset is clamped against it.
        """
        if key not in ("up", "ctrl+p", "down", "ctrl+n", "pageup", "pagedown", "home", "end"):
            return False
        if not self.has_command_output:
            return False
        with self._lock:
            frame = getattr(self, "_last_frame", None)
            window = frame.command_output_window if frame is not None else None
        if window is None:
            render_frame = getattr(self, "render_frame", None)
            if callable(render_frame):
                with contextlib.suppress(Exception):
                    render_frame()
        changed = False
        with self._lock:
            current = int(getattr(self, "_command_output_scroll_offset", 0) or 0)
            frame = getattr(self, "_last_frame", None)
            window = frame.command_output_window if frame is not None else None
            if window is None:
                window = CommandOutputWindow(total_lines=0, content_budget=0, scroll_offset=current)
            # Only intercept navigation keys when the command-output pane actually overflows.
            if window.max_offset <= 0:
                return False
            next_offset = window.scrolled(key)
            if next_offset is not None and next_offset != current:
                self._command_output_scroll_offset = next_offset
                changed = True
        if changed:
            self._invalidate()
        return True

    def clear_command_output(self) -> None:
        self.set_command_output(None)

    def _input_context(self) -> InputContext:
        return InputContext(
            turn_running=self.is_turn_running,
            has_completions=self._completions.visible,
            has_selected_completion=self._completions.index is not None,
            has_command_output=getattr(self, "has_command_output", False),
            draft=self.input.text,
        )

    def _cancel_shell_command(self) -> bool:
        with self._lock:
            task = getattr(self, "_shell_task", None)
        if task is not None and not task.done():
            task.cancel()
            return True
        return False

    def handle_escape(self) -> None:
        action = decide_escape(self._input_context())
        if action is EscapeAction.CANCEL_COMPLETION:
            self._close_completions()
        elif action is EscapeAction.DISMISS_COMMAND_OUTPUT:
            self.clear_command_output()
        elif action is EscapeAction.ABORT_TURN:
            self.abort_turn()
        else:
            self._cancel_shell_command()

    def handle_ctrl_c(self) -> None:
        action = decide_ctrl_c(self._input_context())
        if action is CtrlCAction.ABORT_TURN:
            self.abort_turn()
        elif action is CtrlCAction.CLEAR_DRAFT:
            self.input.clear()
            self._close_completions()
            self._history.reset()
            self._invalidate()
        elif not self._cancel_shell_command():
            now = time.monotonic()
            last_end = float(getattr(self, "_last_turn_end_ts", 0.0) or 0.0)
            last_ctrl_c = float(getattr(self, "_last_idle_ctrl_c_ts", 0.0) or 0.0)
            if last_end > 0.0 and (now - last_end) < 1.5 and (now - last_ctrl_c) > 1.5:
                self._last_idle_ctrl_c_ts = now
                self.set_command_output([Text("Turn just finished — press Ctrl+C again to exit.", style="dim")])
                return
            self.exit()

    def handle_ctrl_d(self) -> None:
        if decide_ctrl_d(self._input_context()) is CtrlDAction.EXIT:
            self.exit()

    def input_submit(self) -> None:
        text_before = self._text_before_cursor()
        action = decide_enter(self._input_context(), text_before)
        if action is EnterAction.APPLY_COMPLETION:
            self.apply_completion()
            return
        if action is EnterAction.INSERT_NEWLINE:
            row, col = self.input.cursor_location
            if col > 0:
                self.input.replace("\n", (row, col - 1), (row, col))
            return
        self.submit_input()

    def _buffer_replay_submit(self, text: str) -> bool:
        """During replay, hold submits so they drain after the restored history."""
        with self._lock:
            # getattr: bare docks built without __init__ (tests) have no replay state.
            if not getattr(self, "_replaying", False) or not text:
                return False
            self._replay_buffer.append(text)
        self._invalidate()
        return True

    def submit_input(self, override_text: str | None = None) -> None:
        if override_text is None:
            text = self.input.text.strip()
            if text:
                self._history.append(text)
            self.input.clear()
            self._close_completions()
            self._history.reset()
        else:
            text = override_text.strip()

        if self._buffer_replay_submit(text):
            return
        with self._lock:
            submit_mode = self._submit_mode
        action = decide_submit(text, turn_running=self.is_turn_running, submit_mode=submit_mode)
        if action is SubmitAction.IGNORE:
            self._invalidate()
        elif action is SubmitAction.STEER:
            if hasattr(self, "clear_command_output"):
                self.clear_command_output()
            if self._steering_queue is not None:
                self._steering_queue.put_nowait(text)
            with self._lock:
                tracker = self._active_tracker
            if tracker is not None:
                tracker.add_steering_message(text)
        elif action is SubmitAction.QUEUE:
            if hasattr(self, "clear_command_output"):
                self.clear_command_output()
            with self._lock:
                self._queued_prompts.append(text)
                count = len(self._queued_prompts)
            preview = text[:60] + ("..." if len(text) > 60 else "")
            with contextlib.suppress(Exception):
                self._printer().block(Text(f"[queued #{count}] {preview}", style="dim"))
            self._invalidate()
        elif action is SubmitAction.RUN_LOCAL_COMMAND:
            self._handle_local_command(text)
        else:
            self._launch_worker(lambda: self._handle_submitted_idle(text))

    def _handle_local_command(self, text: str) -> None:
        """Handle a slash command or `!shell` command typed while a turn is running."""
        if text.strip().startswith("!"):
            self._launch_immediate(lambda: self._run_shell_command_async(text))
            return
        from quartz.core.commands import COMMAND_REGISTRY

        cmd = COMMAND_REGISTRY.lookup(text)
        if cmd is not None and cmd.immediate:
            self._launch_immediate(lambda: self._run_slash_command_async(text))
            return
        self._announce_queued(cmd.name if cmd is not None else text.split()[0])
        self._launch_worker(lambda: self._handle_submitted_idle(text))

    async def _run_slash_command_async(self, text: str) -> None:
        await run_slash_command_async(cast("DockHost", self), text)

    async def _run_shell_command_async(self, text: str) -> None:
        await run_shell_command_async(cast("DockHost", self), text)

    def run_command_text(self, text: str) -> None:
        """Run a slash command chosen from the command palette."""
        if self._buffer_replay_submit(text):
            return
        if self.modal_open:
            return
        if self.is_turn_running:
            self._handle_local_command(text)
            return
        from quartz.core.commands import COMMAND_REGISTRY

        cmd = COMMAND_REGISTRY.lookup(text)
        if cmd is not None and cmd.immediate:
            self._launch_immediate(lambda: self._run_slash_command_async(text))
            return
        self._launch_worker(lambda: self._handle_submitted_idle(text))

    def _announce_queued(self, name: str) -> None:
        with contextlib.suppress(Exception):
            self._printer().block(Text(f"{name} queued — runs when this turn finishes.", style="dim"))
