"""Scrollback-native interactive dock built on an inline Textual application.

The dock owns the bottom strip of the terminal (progress, divider, input,
completions, banner); everything the agent prints is written above it into the
terminal's real scrollback. Textual renders to ``sys.__stdout__`` via a driver
subclass so stdout keeps carrying the session transcript, exactly as the
prompt_toolkit dock did. Mouse tracking stays off by default so terminal-native
selection keeps working.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import inspect
import logging
import signal
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from rich.console import Group
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.containers import Horizontal
from textual.geometry import Size
from textual.screen import ModalScreen, Screen
from textual.widgets import Static

from quartz.tui.banner import BannerState, format_banner_text
from quartz.tui.command_palette import SlashCommandProvider
from quartz.tui.completion import Completion, CompletionEngine
from quartz.tui.dock_turn import (
    execute_dock_turn,
    handle_submitted_idle,
    query_running_bash,
    refresh_tick,
    run_bg_watcher_loop,
    run_slash_command_async,
    signal_abort_turn,
)
from quartz.tui.history import FileHistory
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
from quartz.tui.palette import palette_for, register_themes, set_active_palette
from quartz.tui.render import (
    _active_printer,
    _fmt_stopwatch,
    _spinner_frame,
    set_active_dock,
)
from quartz.tui.replay import _replay_session
from quartz.tui.textual_modals import (
    OptionPicker,
    SearchablePicker,
    TextPrompt,
    ThemePicker,
)
from quartz.tui.textual_output import ScrollbackOutput
from quartz.tui.textual_support import StdoutInlineMixin, mouse_enabled, terminal_size, theme_name
from quartz.tui.textual_widgets import (
    BannerPane,
    CompletionsPane,
    DividerPane,
    DockInput,
    ProgressPane,
    format_completion_rows,
    format_divider_text,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from quartz.tui.dock_turn import DockHost

class DockScreen(Screen[None]):
    """The dock's own screen: as tall as its chrome, never as tall as the terminal.

    This has to be a screen *subclass* rather than a `Screen` rule in the app CSS:
    app CSS outranks a pushed screen's own `DEFAULT_CSS` at equal specificity, so
    `Screen { height: auto }` silently collapsed every full-height panel to zero
    rows in inline mode.
    """

    DEFAULT_CSS = """
    DockScreen {
        height: auto;
        border: none;
        /* The transcript is scrollback written by Rich with the terminal's own
           palette. The dock must continue that canvas, not paint its own: a theme
           contributes accents ($accent, $success, ...), never a background. */
        background: ansi_default;
        color: ansi_default;
    }
    /* Textual's base `Screen:inline` adds a themed border and `height: auto`.
       Restate both at the same specificity so no theme paints a band. */
    DockScreen:inline {
        height: auto;
        border: none;
    }
    """


class TextualDock(ScrollbackOutput, StdoutInlineMixin, App[None]):
    """Inline Textual dock with scrollback output, completions, and modal screens."""

    # Ctrl+P is history in the input, so the palette gets its own chord.
    COMMAND_PALETTE_BINDING = "ctrl+shift+p"
    COMMANDS = App.COMMANDS | {SlashCommandProvider}

    CSS = """
    #progress {
        height: auto;
        max-height: 10;
    }
    #divider {
        height: 1;
    }
    #input-row {
        height: auto;
    }
    #prompt {
        width: 2;
        height: 1;
        color: $accent;
        text-style: bold;
    }
    #input {
        height: auto;
        max-height: 8;
        border: none;
        padding: 0 1 0 0;
        background: transparent;
        color: ansi_default;
    }
    #completions {
        height: auto;
        max-height: 8;
    }
    #banner {
        height: auto;
        max-height: 2;
    }
    """

    def __init__(
        self,
        rt: Any,
        *,
        resumed: bool = False,
        history_path: Path | None = None,
    ) -> None:
        super().__init__()
        self.rt = rt
        self.resumed = resumed
        self._history_path = history_path or (Path.home() / ".quartz" / "history")
        self._history = FileHistory(self._history_path)
        self._history_index = -1
        self._history_draft = ""
        register_themes(self)
        self.theme = theme_name()
        # Keep ANSI native so `ansi_default` reaches the terminal as "default"
        # instead of being translated to Textual's built-in terminal palette.
        self.ansi_color = True
        set_active_palette(palette_for(self.current_theme))

        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._app_thread: int | None = None
        self._worker_lock: asyncio.Lock | None = None
        self._stop_event: asyncio.Event | None = None
        self._abort_event: asyncio.Event | None = None
        self._steering_queue: asyncio.Queue[str] | None = None
        self._submit_mode: str = "steer"
        self._queued_prompts: list[str] = []

        self._turn_running = False
        self._aborting = False
        self._bg_count = 0
        self._bg_jobs: list[dict[str, Any]] = []
        self._live_renderable: Any | None = None
        self._transient_status: Any | None = None
        self._active_tracker: Any | None = None

        self._completions: list[Completion] = []
        self._completion_index: int | None = None
        self._completion_prefix: str = ""
        self._suppress_completions_until: float = 0.0

        self._pending_output: list[str] = []
        self._pending_lock = threading.Lock()

        self._turn_task: asyncio.Task[None] | None = None
        self._previous_sigwinch: Any = None

        self._engine = CompletionEngine(self.rt.cwd)

    # ------------------------------------------------------------------
    # Composition & lifecycle
    # ------------------------------------------------------------------

    def get_default_screen(self) -> Screen[None]:
        return DockScreen()

    def compose(self) -> ComposeResult:
        yield ProgressPane(id="progress")
        yield DividerPane("", id="divider")
        with Horizontal(id="input-row"):
            yield Static("▌", id="prompt")
            yield DockInput(id="input", placeholder="Ask anything, or /help")
        yield CompletionsPane(id="completions")
        yield BannerPane(self._banner_text, id="banner")

    @property
    def input(self) -> DockInput:
        return self.query_one("#input", DockInput)

    @property
    def progress_pane(self) -> ProgressPane:
        return self.query_one("#progress", ProgressPane)

    @property
    def divider_pane(self) -> DividerPane:
        return self.query_one("#divider", DividerPane)

    @property
    def completions_pane(self) -> CompletionsPane:
        return self.query_one("#completions", CompletionsPane)

    @property
    def banner_pane(self) -> BannerPane:
        return self.query_one("#banner", BannerPane)

    def on_mount(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._app_thread = threading.get_ident()
        self._stop_event = asyncio.Event()
        self._abort_event = asyncio.Event()
        self._steering_queue = asyncio.Queue()
        self._worker_lock = asyncio.Lock()
        self.input.host = self
        self.input.focus()
        # Textual erases from one row above the inline region on exit, which would
        # delete the last line written to scrollback. The padding row was already
        # inserted before mount, so zero it for the exit path and keep the text.
        cast(Any, self).INLINE_PADDING = 0
        self._install_resize_handler()
        set_active_dock(self)
        self._refresh_bg_count()
        self._invalidate()

        if self.resumed:
            _replay_session(
                self.rt.messages,
                self.rt.cell_history,
                verbose=self.rt.verbose,
                cell_meta=getattr(self.rt.active_session, "cell_meta", None),
                steering_indices=getattr(self.rt.active_session, "steering_indices", None),
            )

        self.run_worker(
            self._bg_watcher_loop(),
            group="bg",
            exclusive=False,
            exit_on_error=False,
        )
        self.set_interval(0.1, self._tick_refresh)

    def on_unmount(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        set_active_dock(None)
        for group in ("bg", "turn", "command", "modal"):
            self.workers.cancel_group(self, group)
        self._loop = None
        if self._previous_sigwinch is not None:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGWINCH, self._previous_sigwinch)
            self._previous_sigwinch = None

    def run(self, **kwargs: Any) -> None:
        del kwargs
        try:
            super().run(inline=True, mouse=mouse_enabled(), size=terminal_size())
        finally:
            if self.rt.messages:
                from rich.markup import escape

                from quartz.tui.render import console

                name = getattr(self.rt.active_session, "name", None)
                resume_arg = f'"{escape(name)}"' if name else escape(self.rt.active_session.id)
                console.print(
                    f"[dim]Session {escape(self.rt.active_session.id)} saved · "
                    f"resume with: quartz -r {resume_arg}[/dim]"
                )

    # ------------------------------------------------------------------
    # State helpers
    # ------------------------------------------------------------------

    @property
    def is_turn_running(self) -> bool:
        with self._lock:
            return self._turn_running

    @property
    def modal_open(self) -> bool:
        """True while a modal screen is on top of the dock."""
        try:
            stack = self.screen_stack
        except AttributeError:
            return False
        return bool(stack) and isinstance(stack[-1], ModalScreen)

    def _banner_text(self) -> Text:
        with self._lock:
            bg_count = self._bg_count
        state = BannerState(
            model=self.rt.model,
            effort=self.rt.effort,
            cwd=self.rt.cwd,
            usage=self.rt.usage_stats,
            max_context_tokens=self.rt.max_context_tokens,
            bg_count=bg_count,
        )
        return format_banner_text(state, self.terminal_width, palette_for(self.current_theme))

    def _progress_renderable(self) -> Any | None:
        with self._lock:
            aborting = self._aborting
            live = self._live_renderable
            status = self._transient_status
            jobs = list(self._bg_jobs)
        if aborting:
            return Text("Aborting...", style="dim")
        if live is not None:
            return live
        if status is not None:
            return status
        if jobs:
            from quartz.kernel.actions import describe_job_label

            lines: list[Text] = []
            for job in jobs[:3]:
                label = describe_job_label(str(job.get("command", "")))
                elapsed_s = float(job.get("elapsed_s", 0.0) or 0.0)
                lines.append(
                    Text(
                        f"{_spinner_frame(elapsed_s)} {label}... {_fmt_stopwatch(elapsed_s)}"
                        f" (pid {job.get('pid', '?')})",
                        style="dim",
                    )
                )
            return Group(*lines)
        return None

    def _divider_text(self) -> Text:
        with self._lock:
            running = self._turn_running
            aborting = self._aborting
            submit_mode = self._submit_mode
            queued_count = len(self._queued_prompts)
        return format_divider_text(
            width=self.terminal_width,
            running=running,
            aborting=aborting,
            submit_mode=submit_mode,
            queued_count=queued_count,
        )

    def _invalidate(self) -> None:
        def _do() -> None:
            try:
                self.progress_pane.show(self._progress_renderable())
                self.divider_pane.show(self._divider_text())
                self.banner_pane.refresh_banner()
            except Exception:
                logger.debug("Dock refresh failed", exc_info=True)

        if self._on_app_thread():
            _do()
        else:
            try:
                self.call_from_thread(_do)
            except Exception:
                logger.debug("Dock invalidate dropped (app not running)", exc_info=True)

    def _refresh_bg_count(self) -> None:
        count, jobs = query_running_bash(self.rt)
        with self._lock:
            changed = count != self._bg_count or jobs != self._bg_jobs
            self._bg_count = count
            self._bg_jobs = jobs
        if changed:
            self._invalidate()

    async def _bg_watcher_loop(self) -> None:
        await run_bg_watcher_loop(cast("DockHost", self))

    def _tick_refresh(self) -> None:
        refresh_tick(cast("DockHost", self))

    def set_live_renderable(self, renderable: Any | None) -> None:
        with self._lock:
            self._live_renderable = renderable

        def _do() -> None:
            self.progress_pane.show(self._progress_renderable())

        if self._on_app_thread():
            _do()
        else:
            try:
                self.call_from_thread(_do)
            except Exception:
                logger.debug("Live renderable update dropped", exc_info=True)

    def set_transient_status(self, status: Any | None) -> None:
        with self._lock:
            self._transient_status = status

        def _do() -> None:
            self.progress_pane.show(self._progress_renderable())

        if self._on_app_thread():
            _do()
        else:
            try:
                self.call_from_thread(_do)
            except Exception:
                logger.debug("Transient status update dropped", exc_info=True)

    def toggle_submit_mode(self) -> str:
        with self._lock:
            self._submit_mode = "queue" if self._submit_mode == "steer" else "steer"
            mode = self._submit_mode
        self._invalidate()
        return mode

    def _notify(self, title: str, body: str = "") -> None:
        if getattr(self.rt, "plain_output", False) or not getattr(self.rt, "notifications", True):
            return
        from quartz.tui.notify import notify_desktop

        notify_desktop(title, body, enabled=True)
        if self._app_thread is not None:

            def _toast() -> None:
                with contextlib.suppress(Exception):
                    self.notify(body or title, title=title, timeout=4)

            try:
                if self._on_app_thread():
                    _toast()
                else:
                    self.call_from_thread(_toast)
            except Exception:
                logger.debug("Toast dropped", exc_info=True)

    # ------------------------------------------------------------------
    # Completions & history
    # ------------------------------------------------------------------

    def _text_before_cursor(self) -> str:
        text = self.input.text
        row, col = self.input.cursor_location
        lines = text.split("\n")
        if row <= 0:
            return lines[0][:col] if lines else ""
        before = "\n".join(lines[:row])
        if row < len(lines):
            before += "\n" + lines[row][:col]
        return before

    def _refresh_completions(self) -> None:
        if self.modal_open or time.monotonic() < self._suppress_completions_until:
            self._close_completions()
            return
        before = self._text_before_cursor()
        self._completion_prefix = before
        completions = self._engine.complete(before)
        if [c.value for c in completions] != [c.value for c in self._completions]:
            self._completion_index = None
        self._completions = completions
        self._paint_completions()

    def _paint_completions(self) -> None:
        if not self._completions:
            self.completions_pane.show(None)
            return
        self.completions_pane.show(
            format_completion_rows(self._completions, self._completion_index, self.terminal_width)
        )

    def completions_visible(self) -> bool:
        return bool(self._completions)

    def cycle_completion(self, delta: int) -> None:
        if not self._completions:
            return
        count = len(self._completions)
        if self._completion_index is None:
            self._completion_index = 0 if delta > 0 else count - 1
        else:
            self._completion_index = (self._completion_index + delta) % count
        self._paint_completions()

    def _close_completions(self) -> None:
        self._completions = []
        self._completion_index = None
        self.completions_pane.show(None)

    def apply_selected_completion(self) -> None:
        if self._completion_index is None or not self._completions:
            return
        completion = self._completions[self._completion_index]
        self._refresh_completions()
        # Recompute the prefix: the cursor may have moved since the popup opened.
        end = len(self._text_before_cursor())
        if completion.start > end:
            return
        self._suppress_completions_until = time.monotonic() + 0.2
        start_loc = cast(Any, self.input.document).get_location_from_index(completion.start)
        end_loc = cast(Any, self.input.document).get_location_from_index(end)
        self.input.replace(completion.value, start_loc, end_loc)
        new_cursor = completion.start + len(completion.value)
        self.input.move_cursor(cast(Any, self.input.document).get_location_from_index(new_cursor))
        self._close_completions()

    def history_prev(self) -> bool:
        entries = self._history.load()
        if not entries:
            return False
        if self._history_index < 0:
            self._history_draft = self.input.text
        next_index = min(self._history_index + 1, len(entries) - 1)
        if next_index == self._history_index:
            return True
        self._history_index = next_index
        self._load_history_entry(entries[next_index])
        return True

    def history_next(self) -> bool:
        if self._history_index < 0:
            return False
        entries = self._history.load()
        self._history_index -= 1
        if self._history_index < 0:
            self._load_history_entry(self._history_draft)
        else:
            self._load_history_entry(entries[self._history_index])
        return True

    def _load_history_entry(self, text: str) -> None:
        self.input.load_text(text)
        self.input.move_cursor(cast(Any, self.input.document).end)
        self._refresh_completions()

    # ------------------------------------------------------------------
    # Input actions & turn execution
    # ------------------------------------------------------------------

    def _input_context(self) -> InputContext:
        return InputContext(
            turn_running=self.is_turn_running,
            has_completions=bool(self._completions),
            has_selected_completion=self._completion_index is not None,
            draft=self.input.text,
        )

    def handle_escape(self) -> None:
        action = decide_escape(self._input_context())
        if action is EscapeAction.CANCEL_COMPLETION:
            self._close_completions()
        elif action is EscapeAction.ABORT_TURN:
            self.abort_turn()

    def handle_ctrl_c(self) -> None:
        action = decide_ctrl_c(self._input_context())
        if action is CtrlCAction.ABORT_TURN:
            self.abort_turn()
        elif action is CtrlCAction.CLEAR_DRAFT:
            self.input.clear()
            self._close_completions()
            self._invalidate()
        else:
            self.exit()

    def handle_ctrl_d(self) -> None:
        if decide_ctrl_d(self._input_context()) is CtrlDAction.EXIT:
            self.exit()

    def input_submit(self) -> None:
        text_before = self._text_before_cursor()
        action = decide_enter(self._input_context(), text_before)
        if action is EnterAction.APPLY_COMPLETION:
            self.apply_selected_completion()
            return
        if action is EnterAction.INSERT_NEWLINE:
            row, col = self.input.cursor_location
            if col > 0:
                self.input.replace("\n", (row, col - 1), (row, col))
            return
        self.submit_input()

    def submit_input(self, override_text: str | None = None) -> None:
        if override_text is None:
            text = self.input.text.strip()
            if text:
                self._history.append(text)
            self.input.clear()
            self._close_completions()
            self._history_index = -1
            self._history_draft = ""
        else:
            text = override_text.strip()

        with self._lock:
            submit_mode = self._submit_mode
        action = decide_submit(text, turn_running=self.is_turn_running, submit_mode=submit_mode)
        if action is SubmitAction.IGNORE:
            self._invalidate()
        elif action is SubmitAction.STEER:
            if self._steering_queue is not None:
                self._steering_queue.put_nowait(text)
            with self._lock:
                tracker = self._active_tracker
            if tracker is not None:
                tracker.add_steering_message(text)
        elif action is SubmitAction.QUEUE:
            with self._lock:
                self._queued_prompts.append(text)
                count = len(self._queued_prompts)
            preview = text[:60] + ("..." if len(text) > 60 else "")
            with contextlib.suppress(Exception):
                _active_printer().block(Text(f"[queued #{count}] {preview}", style="dim"))
            self._invalidate()
        elif action is SubmitAction.RUN_LOCAL_COMMAND:
            self._handle_local_command(text)
        else:
            self._launch_worker(lambda: self._handle_submitted_idle(text))

    def _handle_local_command(self, text: str) -> None:
        """Handle a slash command typed while a turn is running."""
        from quartz.tui.commands import COMMAND_REGISTRY

        cmd = COMMAND_REGISTRY.lookup(text)
        if cmd is not None and cmd.immediate:
            self._launch_immediate(lambda: self._run_slash_command_async(text))
            return
        self._announce_queued(cmd.name if cmd is not None else text.split()[0])
        self._launch_worker(lambda: self._handle_submitted_idle(text))

    async def _run_slash_command_async(self, text: str) -> None:
        await run_slash_command_async(cast("DockHost", self), text)

    def run_command_text(self, text: str) -> None:
        """Run a slash command chosen from the command palette."""
        if self.modal_open:
            return
        self._launch_immediate(lambda: self._run_slash_command_async(text))

    def _announce_queued(self, name: str) -> None:
        with contextlib.suppress(Exception):
            _active_printer().block(
                Text(f"{name} queued — runs when this turn finishes.", style="dim")
            )

    def _get_worker_lock(self) -> asyncio.Lock:
        if self._worker_lock is None:
            self._worker_lock = asyncio.Lock()
        return self._worker_lock

    def _launch_worker(self, fn: Callable[[], Awaitable[None] | None]) -> None:
        """Run ``fn`` in a Textual worker, serialized behind the turn lock."""
        self.run_worker(
            self._run_worker(fn, use_lock=True),
            group="turn",
            exclusive=False,
            exit_on_error=False,
        )

    def _launch_immediate(self, fn: Callable[[], Awaitable[None] | None]) -> None:
        """Run ``fn`` in a Textual worker without waiting for the turn lock."""
        self.run_worker(
            self._run_worker(fn, use_lock=False),
            group="command",
            exclusive=False,
            exit_on_error=False,
        )

    async def _run_worker(
        self,
        fn: Callable[[], Awaitable[None] | None],
        *,
        use_lock: bool,
    ) -> None:
        try:
            if use_lock:
                async with self._get_worker_lock():
                    result = fn()
                    if inspect.isawaitable(result):
                        await result
            else:
                result = fn()
                if inspect.isawaitable(result):
                    await result
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Dock worker failed")

    async def _handle_submitted_idle(self, text: str) -> None:
        await handle_submitted_idle(cast("DockHost", self), text, active_printer=_active_printer())

    async def _execute_dock_turn(self) -> None:
        await execute_dock_turn(cast("DockHost", self), active_printer=_active_printer())

    def abort_turn(self) -> None:
        with self._lock:
            if not self._turn_running:
                return
            self._aborting = True
        signal_abort_turn(
            self.rt,
            self._abort_event,
            self._turn_task,
            self._loop,
        )
        self._invalidate()

    # ------------------------------------------------------------------
    # Modal bridge (called from worker threads by slash commands)
    # ------------------------------------------------------------------

    def run_screen(self, screen: ModalScreen[Any]) -> Any:
        """Push a modal screen in a Textual worker and block the calling thread.

        Slash-command handlers are synchronous, so the caller keeps its blocking
        API. The screen itself runs in a worker via ``push_screen_wait``, which
        keeps the app loop free and lets Textual own the screen lifecycle.
        """
        if self._on_app_thread():
            raise RuntimeError("modal screens must not block the app thread")
        loop = self._loop
        if loop is None or not loop.is_running() or not self.is_running:
            raise RuntimeError("the dock is not running")
        result: concurrent.futures.Future[Any] = concurrent.futures.Future()

        async def _show() -> None:
            try:
                value = await self.push_screen_wait(screen)
            except BaseException as exc:
                if not result.done():
                    result.set_exception(exc)
                raise
            if not result.done():
                result.set_result(value)

        def _start() -> None:
            try:
                self.run_worker(_show(), group="modal", exclusive=False, exit_on_error=False)
            except BaseException as exc:
                if not result.done():
                    result.set_exception(exc)

        loop.call_soon_threadsafe(_start)
        value = result.result()
        self._invalidate()
        return value

    def pick_option(
        self, title: str, options: list[tuple[str, str]], current: str | None = None
    ) -> str | None:
        if not options:
            return None
        return self.run_screen(OptionPicker(title, options, current))

    def pick_searchable_option(
        self,
        title: str,
        options: list[tuple[str, str]],
        current: str | None = None,
        *,
        allow_custom: bool = True,
        max_visible: int = 15,
    ) -> str | None:
        return self.run_screen(
            SearchablePicker(
                title,
                options,
                current,
                allow_custom=allow_custom,
                max_visible=max_visible,
            )
        )

    def prompt_input(self, label: str, *, secret: bool = False, default: str = "") -> str | None:
        return self.run_screen(TextPrompt(label, secret=secret, default=default))

    def pick_theme(self, current: str) -> str | None:
        """Preview themes live while the user moves through the list."""
        return self.run_screen(ThemePicker(current))

    def apply_theme(self, name: str) -> str:
        """Set the theme on the app loop and repaint the palette-driven chrome."""

        def _apply() -> None:
            from quartz.tui.palette import apply_theme

            apply_theme(self, name)
            set_active_palette(palette_for(self.current_theme))
            self._invalidate()

        if self._on_app_thread():
            _apply()
        else:
            self.call_from_thread(_apply)
        return name

    # ------------------------------------------------------------------
    # Resize handling: Textual's inline driver clears the whole screen on
    # SIGWINCH, which would wipe the visible transcript. Post a Resize event
    # ourselves and let the compositor repaint the region instead.
    # ------------------------------------------------------------------

    def _install_resize_handler(self) -> None:
        if not hasattr(signal, "SIGWINCH"):
            return
        if threading.current_thread() is not threading.main_thread():
            return
        try:
            self._previous_sigwinch = signal.getsignal(signal.SIGWINCH)
            loop = self._loop
            app = self

            def _on_resize(signum: int, frame: Any) -> None:
                del signum, frame
                columns, lines = terminal_size()
                if loop is None or loop.is_closed():
                    return
                event = events.Resize(Size(columns, lines), Size(columns, lines))
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(app.post_message, event)

            signal.signal(signal.SIGWINCH, _on_resize)
        except (ValueError, OSError):
            logger.debug("Could not install SIGWINCH handler", exc_info=True)

    def on_resize(self, event: events.Resize) -> None:
        del event
        self._invalidate()
        self._paint_completions()

    def on_text_area_changed(self, event: DockInput.Changed) -> None:
        if event.text_area is self.input:
            self._refresh_completions()

    def on_text_area_selection_changed(self, event: DockInput.SelectionChanged) -> None:
        if event.text_area is self.input:
            self._refresh_completions()
