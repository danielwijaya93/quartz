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
import contextlib
import inspect
import logging
import signal
import threading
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

from quartz.core.loop_model import SteeringQueue
from quartz.tui.banner import BannerState, branch_for, format_banner_text
from quartz.tui.command_palette import SlashCommandProvider
from quartz.tui.completion import CompletionEngine
from quartz.tui.dock_completions import CompletionPopup
from quartz.tui.dock_history import HistoryNavigator
from quartz.tui.dock_input_flow import DockInputFlowMixin
from quartz.tui.dock_turn import (
    execute_dock_turn,
    handle_submitted_idle,
    query_running_bash,
    refresh_tick,
    replay_and_drain,
    run_bg_watcher_loop,
    signal_abort_turn,
)
from quartz.tui.palette import palette_for, register_themes, set_active_palette
from quartz.tui.render import (
    _active_printer,
    _fmt_stopwatch,
    _spinner_frame,
    set_active_dock,
)
from quartz.tui.textual_output import ScrollbackOutput
from quartz.tui.textual_support import StdoutInlineMixin, mouse_enabled, terminal_size, theme_name
from quartz.tui.textual_widgets import (
    BannerPane,
    CompletionsPane,
    DividerPane,
    DockInput,
    ProgressPane,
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
    DockScreen:inline { height: auto; border: none; }
    DockScreen:ansi:inline { border: none; } /* beat Screen:ansi:inline (0,2,1) tall borders */
    """


class TextualDock(DockInputFlowMixin, ScrollbackOutput, StdoutInlineMixin, App[None]):
    """Inline Textual dock with scrollback output, completions, and modal screens."""

    # Ctrl+P is history in the input, so the palette gets its own chord.
    COMMAND_PALETTE_BINDING = "ctrl+shift+p"
    COMMANDS = App.COMMANDS | {SlashCommandProvider}

    CSS = """
    #progress {
        height: auto;
        max-height: 70vh;
    }
    #divider, #divider-lower { height: 1; }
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
        self._history = HistoryNavigator(self._history_path)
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
        self._replaying, self._turn_running, self._aborting = False, False, False
        self._replay_buffer: list[str] = []
        self._bg_count = 0
        self._bg_jobs: list[dict[str, Any]] = []
        self._live_renderable: Any | None = None
        self._transient_status: Any | None = None
        self._active_tracker: Any | None = None

        self._completions = CompletionPopup()

        self._pending_output: list[str] = []
        self._pending_lock = threading.Lock()
        self._painted_width: int | None = None

        self._turn_task: asyncio.Task[None] | None = None
        self._previous_sigwinch: Any = None
        self._sigwinch_timer: asyncio.TimerHandle | None = None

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
            yield DockInput(id="input")
        yield CompletionsPane(id="completions")
        yield DividerPane("", id="divider-lower")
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
        self._steering_queue = SteeringQueue()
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
            self._replaying = True
            self.run_worker(self._replay_and_drain(), group="replay", exclusive=False, exit_on_error=False)

        self._engine.prewarm()  # warm the @file cache off-loop; first "@" must not stall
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
        for group in ("bg", "turn", "command", "modal", "replay"):
            self.workers.cancel_group(self, group)
        if self._sigwinch_timer is not None:
            self._sigwinch_timer.cancel()
            self._sigwinch_timer = None
        self._loop = None
        if self._previous_sigwinch is not None:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGWINCH, self._previous_sigwinch)
            self._previous_sigwinch = None

    def run(self, **kwargs: Any) -> None:
        del kwargs
        from quartz.tui.textual_support import finish_dock_exit

        interrupted = False
        try:
            super().run(inline=True, mouse=mouse_enabled(), size=terminal_size())
        except BaseException:
            interrupted = True
            raise
        finally:
            finish_dock_exit(self.rt, interrupted=interrupted)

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
        state = BannerState(model=self.rt.model, effort=self.rt.effort, cwd=self.rt.cwd,
                            usage=self.rt.usage_stats, max_context_tokens=self.rt.max_context_tokens, bg_count=bg_count,
                            branch=branch_for(self.rt.cwd))
        return format_banner_text(state, self.terminal_width, palette_for(self.current_theme))

    def _progress_renderable(self) -> Any | None:
        with self._lock:
            aborting, live, status = self._aborting, self._live_renderable, self._transient_status
            jobs, replaying = list(self._bg_jobs), getattr(self, "_replaying", False)
            buf = getattr(self, "_replay_buffer", [])
            suffix = f" · {len(buf)} queued" if buf else ""
        if aborting:
            return Text("Aborting...", style="dim")
        if replaying:
            return Text(f"Restoring session...{suffix}", style="dim")
        if live is not None:
            return live
        if status is not None:
            return status
        if jobs:
            from quartz.core.cell_summary import describe_job_label

            lines: list[Text] = []
            for job in jobs[:3]:
                label = describe_job_label(str(job.get("command", "")))
                elapsed_s = float(job.get("elapsed_s", 0.0) or 0.0)
                spin = f"{_spinner_frame(elapsed_s)} {label}... {_fmt_stopwatch(elapsed_s)} (pid {job.get('pid', '?')})"
                lines.append(Text(spin, style="dim"))
            return Group(*lines)
        return None

    def _divider_text(self) -> Text:
        with self._lock:
            aborting = self._aborting
            queued_count = len(self._queued_prompts)
        return format_divider_text(width=self.terminal_width, aborting=aborting,
                                   queued_count=queued_count)

    def _invalidate(self) -> None:
        def _do() -> None:
            try:
                self.progress_pane.show(self._progress_renderable())
                self.divider_pane.show(self._divider_text())
                plain = format_divider_text(width=self.terminal_width)
                self.query_one("#divider-lower", DividerPane).show(plain)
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

    def _printer(self) -> Any:
        return _active_printer()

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

    async def _replay_and_drain(self) -> None:
        await replay_and_drain(cast("DockHost", self))  # logic in dock_turn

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

    def apply_theme(self, name: str) -> str:
        """Set the theme and repaint the palette-driven chrome."""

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
    # Screens (awaited from command workers)
    # ------------------------------------------------------------------

    async def ask(self, screen: ModalScreen[Any]) -> Any:
        """Push a screen and wait for it, from inside a command worker.

        Slash commands run as Textual workers, so ``push_screen_wait`` is the
        supported path: the app loop stays free and Textual owns the lifecycle.
        """
        return await self.push_screen_wait(screen)

    # ------------------------------------------------------------------
    # Resize handling: Textual's inline driver clears the whole screen on
    # SIGWINCH, which would wipe the visible transcript. Debounce SIGWINCH,
    # rebuild the buffered scrollback at the live width when width changes,
    # then post Resize so the compositor repaints the dock cleanly below it.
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

            def _apply_resize() -> None:
                app._sigwinch_timer = None
                cols, rows = terminal_size()
                app.rebuild_scrollback_for_width(cols)
                app.post_message(events.Resize(Size(cols, rows), Size(cols, rows)))

            def _schedule_resize() -> None:
                if app._sigwinch_timer is not None:
                    app._sigwinch_timer.cancel()
                if loop is not None and not loop.is_closed():
                    app._sigwinch_timer = loop.call_later(0.08, _apply_resize)

            def _on_resize(_signum: int, _frame: Any) -> None:
                if loop is not None and not loop.is_closed():
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(_schedule_resize)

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
