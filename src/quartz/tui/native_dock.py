"""Lightweight scrollback-native interactive dock built on Rich + ANSI VT100.

Zero Textual dependency: owns raw stdin, bottom-region rendering, scrollback
emission above the dock, and inline modals directly on ``asyncio``.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO, cast

from rich.text import Text

from quartz.core.loop import SteeringQueue
from quartz.tui.banner import BannerState, branch_for, format_banner_text
from quartz.tui.completion import CompletionEngine
from quartz.tui.dock_completions import CompletionDebouncer, CompletionPopup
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
from quartz.tui.native_editor import TextBuffer
from quartz.tui.native_keys import InputEvent, KeyDecoder, KeyEvent, PasteEvent
from quartz.tui.native_modals import NativeModal
from quartz.tui.native_pickers import NativeCommandPalette
from quartz.tui.native_renderer import (
    DockFrame,
    DockFrameState,
    InlineRenderer,
    build_progress_renderable,
    compose_dock_frame,
    format_divider_text,
)
from quartz.tui.native_terminal import TerminalSession, finish_dock_exit, terminal_size
from quartz.tui.palette import active_palette, palette_for_name, resolve_theme_name, set_active_palette
from quartz.tui.render import _active_printer, set_active_dock

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from quartz.tui.dock_turn import DockHost

_ESC_TIMEOUT_S = 0.03
_FRAME_INTERVAL_S = 0.008


class NativeDock(DockInputFlowMixin):
    """Scrollback-native inline dock running directly on asyncio + Rich + VT100."""

    def __init__(
        self,
        rt: Any,
        *,
        resumed: bool = False,
        history_path: Path | None = None,
        stream: TextIO | None = None,
        size_fn: Callable[[], tuple[int, int]] | None = None,
    ) -> None:
        self.rt = rt
        self.resumed = resumed
        self._history_path = history_path or (Path.home() / ".quartz" / "history")
        self._history = HistoryNavigator(self._history_path)
        self._stream: TextIO = stream if stream is not None else (sys.__stdout__ or sys.stdout)
        self._size_fn = size_fn or terminal_size
        self._renderer = InlineRenderer(self._stream)
        self._terminal = TerminalSession(self._stream)
        self._decoder = KeyDecoder()

        self._theme_name = resolve_theme_name()
        set_active_palette(palette_for_name(self._theme_name))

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
        self._bg_jobs_sig: tuple[tuple[Any, ...], ...] = ()
        self._live_renderable: Any | None = None
        self._transient_status: Any | None = None
        self._command_output: list[Any] | None = None
        self._command_output_scroll_offset = 0
        self._last_frame: DockFrame | None = None
        self._active_tracker: Any | None = None
        self._turn_task: asyncio.Task[None] | None = None
        self._shell_task: asyncio.Task[Any] | None = None
        self._last_submitted_draft: tuple[str, list[Any], int] | None = None
        self._last_turn_end_ts: float = 0.0
        self._last_idle_ctrl_c_ts: float = 0.0

        self._editor = TextBuffer(
            "",
            multiline=True,
            placeholder="Ask anything · /help · @file · !cmd · Ctrl+Shift+P",
        )
        self._completions = CompletionPopup()
        self._completion_debouncer = CompletionDebouncer()
        self._engine = CompletionEngine(self.rt.cwd)

        self._modal_stack: list[NativeModal] = []
        self._tasks: set[asyncio.Task[Any]] = set()
        self._paint_scheduled = False
        self._paint_timer: asyncio.TimerHandle | None = None
        self._last_paint_ts = 0.0
        self._cached_dims: tuple[int, int] | None = None
        self._esc_timer: asyncio.TimerHandle | None = None
        self._exiting = False

    # -- DockInputFlowMixin & DockHost properties -------------------------

    @property
    def input(self) -> Any:
        return self._editor

    @property
    def last_frame(self) -> DockFrame | None:
        return self._last_frame

    @property
    def is_turn_running(self) -> bool:
        with self._lock:
            return self._turn_running

    @property
    def modal_open(self) -> bool:
        return bool(getattr(self, "_modal_stack", None))

    @property
    def is_running(self) -> bool:
        return self._loop is not None and not self._exiting

    @property
    def theme(self) -> str:
        return self._theme_name

    def _refresh_terminal_dims(self) -> tuple[int, int]:
        try:
            cols, rows = self._size_fn()
            dims = (max(20, int(cols)), max(10, int(rows)))
        except Exception:
            dims = (80, 24)
        self._cached_dims = dims
        return dims

    def _terminal_dims(self) -> tuple[int, int]:
        cached = self._cached_dims
        if cached is not None and self._loop is not None:
            return cached
        return self._refresh_terminal_dims()

    terminal_width = property(lambda self: self._terminal_dims()[0])
    terminal_height = property(lambda self: self._terminal_dims()[1])

    # -- Lifecycle --------------------------------------------------------
    def run(self, **kwargs: Any) -> None:
        del kwargs
        interrupted = False
        try:
            asyncio.run(self._run_async())
        except KeyboardInterrupt:
            interrupted = True
        except BaseException:
            interrupted = True
            raise
        finally:
            finish_dock_exit(self.rt, interrupted=interrupted, auto_name=False)

    async def _run_async(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._app_thread = threading.get_ident()
        self._stop_event = asyncio.Event()
        self._abort_event = asyncio.Event()
        self._steering_queue = SteeringQueue()
        self._worker_lock = asyncio.Lock()
        self._exiting = False

        self._terminal.enter(self._loop, on_bytes=self._on_stdin_bytes, on_resize=self._on_resize)
        self._refresh_terminal_dims()
        bg_task: asyncio.Task[Any] | None = None
        tick_task: asyncio.Task[Any] | None = None
        clean_exit = False
        try:
            set_active_dock(self)
            self._refresh_bg_count()
            self._paint_now()

            if self.resumed:
                self._replaying = True
                self._spawn(self._replay_and_drain())

            self._engine.prewarm()
            astart_fn = getattr(self.rt.kernel, "astart", None)
            if callable(astart_fn):
                with contextlib.suppress(Exception):
                    await astart_fn()
            bg_task = self._spawn(self._bg_watcher_loop())
            tick_task = self._spawn(self._tick_loop())
            await self._stop_event.wait()
            clean_exit = True
        finally:
            self._exiting = True
            set_active_dock(None)
            if self._esc_timer is not None:
                self._esc_timer.cancel()
                self._esc_timer = None
            if self._paint_timer is not None:
                self._paint_timer.cancel()
                self._paint_timer = None
            self._paint_scheduled = False
            self._completion_debouncer.cancel()
            tasks_to_cancel = [t for t in (bg_task, tick_task, *list(self._tasks)) if t is not None]
            for task in tasks_to_cancel:
                if not task.done():
                    task.cancel()
            # Restore terminal state before awaiting background tasks so a hung task
            # or second interrupt can never leave the terminal stuck in raw mode.
            self._renderer.clear_region()
            self._terminal.leave(self._loop)
            if self._tasks:
                await asyncio.gather(*self._tasks, return_exceptions=True)
            from quartz.core.session_naming import (
                EXIT_AUTO_NAME_TIMEOUT_S,
                auto_name_session,
                cancel_pending_auto_name,
            )

            if clean_exit:
                await auto_name_session(self.rt, timeout_s=EXIT_AUTO_NAME_TIMEOUT_S)
            else:
                cancel_pending_auto_name()
            self._loop = None
            self._cached_dims = None

    def exit(self, result: Any = None, return_code: int = 0, message: Any = None) -> None:
        del result, return_code, message
        self._exiting = True
        if self._stop_event is not None:
            if self._on_app_thread():
                self._stop_event.set()
            elif self._loop is not None and not self._loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    self._loop.call_soon_threadsafe(self._stop_event.set)

    # -- Stdin & key dispatch ---------------------------------------------

    def _on_stdin_bytes(self, chunk: bytes) -> None:
        if not chunk:
            self.exit()
            return
        if self._esc_timer is not None:
            self._esc_timer.cancel()
            self._esc_timer = None
        for evt in self._decoder.feed(chunk):
            self.dispatch_event(evt)
        if self._decoder.has_pending_escape and self._loop is not None:
            self._esc_timer = self._loop.call_later(_ESC_TIMEOUT_S, self._flush_escape)

    def _flush_escape(self) -> None:
        self._esc_timer = None
        for evt in self._decoder.flush_escape():
            self.dispatch_event(evt)

    def dispatch_event(self, event: InputEvent) -> None:
        """Route one decoded key or paste event to the active modal or composer."""
        if self._modal_stack:
            modal = self._modal_stack[-1]
            modal.handle_event(event)
            self._schedule_paint()
            return
        if isinstance(event, PasteEvent):
            self._handle_paste(event.text)
            return
        self._handle_composer_key(event)

    def _handle_paste(self, text: str) -> None:
        from quartz.core.images import MEDIA_MIME_TYPES, modality_for_mime, rewrite_pasted_media_paths
        from quartz.core.providers_service import check_media_support

        cwd = getattr(self.rt, "cwd", None)
        rewritten = rewrite_pasted_media_paths(text, cwd) if cwd is not None else None
        if rewritten is not None:
            mentions, paths = rewritten
            self._editor.insert(mentions)
            warnings: list[str] = []
            provider_name = getattr(self.rt, "provider_name", "")
            model_name = getattr(self.rt, "model", "")
            for p in paths:
                mime = MEDIA_MIME_TYPES.get(p.suffix.lower())
                if mime:
                    warn = check_media_support(provider_name, model_name, modality_for_mime(mime), mime)
                    if warn and warn not in warnings:
                        warnings.append(warn)
            if warnings:
                self.set_command_output([Text("\n".join(f"Warning: {w}" for w in warnings), style="yellow")])
        else:
            self._editor.insert(text)
        self._refresh_completions()
        self._schedule_paint()

    def _apply_clipboard_image(self, att: Any) -> None:
        if att is None:
            return
        pending = getattr(self.rt, "pending_images", None)
        if pending is None:
            return
        from quartz.core.providers_service import check_media_support

        pending.append(att)
        provider_name = getattr(self.rt, "provider_name", "")
        model_name = getattr(self.rt, "model", "")
        warn = check_media_support(provider_name, model_name, att.resolved_modality, att.mime_type)
        msg = f"Attached {att.label} ({att.mime_type}); {len(pending)} attachment(s) queued for next message."
        if warn:
            msg = f"Warning: {warn}\n{msg}"
        self.set_command_output([Text(msg, style="yellow" if warn else "green")])
        self._schedule_paint()

    async def _handle_clipboard_image_paste(self) -> None:
        from quartz.tui.clipboard import read_clipboard_image

        att = await asyncio.to_thread(read_clipboard_image)
        self._apply_clipboard_image(att)

    def _handle_composer_key(self, event: KeyEvent) -> None:
        key = event.key
        if key == "ctrl+shift+p":
            self._launch_immediate(self._open_command_palette)
            return
        if key == "ctrl+o":
            self._launch_immediate(self._open_turn_inspector)
            return
        if key in ("ctrl+v", "alt+v"):
            if self._loop is not None:
                self._launch_immediate(self._handle_clipboard_image_paste)
            else:
                from quartz.tui.clipboard import read_clipboard_image

                self._apply_clipboard_image(read_clipboard_image())
            return
        if key in ("ctrl+j", "shift+enter", "alt+enter"):
            self._editor.insert("\n")
            self._refresh_completions()
            self._schedule_paint()
            return
        # While the transient command-output pane is showing (and no completion
        # popup owns the arrows), navigation scrolls the pane -- this is the
        # only way to reach /prompt or /helpers output past one screen. The
        # draft is preserved; Esc dismisses the pane and restores the keys.
        if key in ("up", "ctrl+p", "down", "ctrl+n"):
            self._flush_completions()
        if self.has_command_output and not self.completions_visible() and self.scroll_command_output(key):
            return
        handlers: dict[str, Callable[[], Any]] = {
            "enter": self.input_submit,
            "tab": self.apply_completion,
            "up": self._cursor_up_or_history,
            "ctrl+p": self._cursor_up_or_history,
            "down": self._cursor_down_or_history,
            "ctrl+n": self._cursor_down_or_history,
            "ctrl+c": self.handle_ctrl_c,
            "ctrl+d": self.handle_ctrl_d,
            "ctrl+q": self.toggle_submit_mode,
            "escape": self.handle_escape,
        }
        handler = handlers.get(key)
        if handler is not None:
            handler()
        elif self._editor.handle_edit_event(event):
            self._refresh_completions()
        self._schedule_paint()

    def _cursor_up_or_history(self) -> None:
        self._flush_completions()
        if self.completions_visible():
            self.cycle_completion(-1)
            return
        editor_width = max(1, self.terminal_width - 2)
        if self._editor.move_up_visual(editor_width):
            self._refresh_completions()
            return
        if self.history_prev():
            return

    def _cursor_down_or_history(self) -> None:
        self._flush_completions()
        if self.completions_visible():
            self.cycle_completion(1)
            return
        editor_width = max(1, self.terminal_width - 2)
        if self._editor.move_down_visual(editor_width):
            self._refresh_completions()
            return
        if self.history_next():
            return

    async def _open_turn_inspector(self) -> None:
        from quartz.tui.native_screens import NativeTurnInspectorModal

        await self.ask(NativeTurnInspectorModal(self.rt))

    async def _open_command_palette(self) -> None:
        chosen = await self.ask(NativeCommandPalette(cwd=self.rt.cwd))
        if isinstance(chosen, str) and chosen:
            from quartz.core.commands import COMMAND_REGISTRY

            if COMMAND_REGISTRY.lookup(chosen) is not None:
                self.run_command_text(chosen)
            else:
                self._editor.load_text(f"{chosen} ")
                self._editor.move_cursor(self._editor.document.end)
                self._close_completions()
                self._invalidate()

    # -- Frame composition & painting -------------------------------------

    def _build_frame_state(self, width: int, height: int) -> DockFrameState:
        """Capture an immutable snapshot of dock state for pure frame composition."""
        with self._lock:
            command_output = tuple(self._command_output) if self._command_output else ()
            scroll_offset = int(getattr(self, "_command_output_scroll_offset", 0) or 0)
            bg_jobs = tuple(self._bg_jobs)
        return DockFrameState(
            width=width,
            max_height=height,
            progress=self._progress_renderable(),
            divider_top=self._divider_text(width),
            editor=self._editor,
            banner=self._banner_text(width),
            completion_items=tuple(self._completions.items),
            completion_selected=self._completions.index,
            bg_jobs=bg_jobs,
            command_output=command_output,
            command_output_scroll_offset=scroll_offset,
        )

    def compose_frame(
        self,
        *,
        width: int | None = None,
        height: int | None = None,
    ) -> DockFrame:
        """Compose and record the immutable ``DockFrame`` for the current dock state."""
        if width is None or height is None:
            dims_w, dims_h = self._terminal_dims()
            if width is None:
                width = dims_w
            if height is None:
                height = dims_h
        frame = compose_dock_frame(self._build_frame_state(width, height))
        with self._lock:
            self._last_frame = frame
            if frame.command_output_window is not None:
                # Write the clamped offset back so a resize/rewrap cannot leave
                # the requested offset past the end of the pane.
                self._command_output_scroll_offset = frame.command_output_window.scroll_offset
        return frame

    def render_frame(
        self,
        *,
        width: int | None = None,
        height: int | None = None,
    ) -> tuple[list[str], tuple[int, int] | None]:
        """Build the ANSI lines and optional cursor position for the current frame."""
        if self._modal_stack:
            if width is None:
                width = self._terminal_dims()[0]
            return self._modal_stack[-1].render(width)
        frame = self.compose_frame(width=width, height=height)
        return list(frame.lines), frame.cursor

    def _paint_now(self, *, force: bool = False) -> None:
        if self._paint_timer is not None:
            self._paint_timer.cancel()
            self._paint_timer = None
        self._paint_scheduled = False
        if self._exiting:
            return
        width, height = self._terminal_dims()
        lines, cursor = self.render_frame(width=width, height=height)
        self._renderer.paint(lines, cursor, width=width, height=height, force=force)
        self._last_paint_ts = time.monotonic()

    def _schedule_paint(self, *, immediate: bool = False) -> None:
        if self._exiting:
            return
        if self._loop is None or self._loop.is_closed():
            return
        if not self._on_app_thread():
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._schedule_paint)
            return
        if self._paint_scheduled:
            if immediate and self._paint_timer is not None:
                self._paint_timer.cancel()
                self._paint_timer = None
                self._loop.call_soon(self._paint_now)
            return
        self._paint_scheduled = True
        elapsed = time.monotonic() - self._last_paint_ts
        if immediate or elapsed >= _FRAME_INTERVAL_S:
            self._loop.call_soon(self._paint_now)
        else:
            delay = max(0.001, _FRAME_INTERVAL_S - elapsed)
            self._paint_timer = self._loop.call_later(delay, self._paint_now)

    def emit_renderable(self, *objects: Any, leading_newline: bool = False, **kwargs: Any) -> None:
        """Render Rich object(s) offscreen and queue them for real scrollback."""
        self._renderer.queue_renderable(
            *objects,
            width=self.terminal_width,
            leading_newline=leading_newline,
            **kwargs,
        )
        self._schedule_paint()

    # -- Dock state & panelling -------------------------------------------

    def _banner_text(self, width: int) -> Text:
        with self._lock:
            bg_count = self._bg_count
        state = BannerState(
            model=self.rt.model,
            effort=self.rt.effort,
            cwd=self.rt.cwd,
            usage=self.rt.usage_stats,
            max_context_tokens=self.rt.max_context_tokens,
            bg_count=bg_count,
            branch=branch_for(self.rt.cwd),
        )
        return format_banner_text(state, width, active_palette())

    def _progress_renderable(self) -> Any | None:
        with self._lock:
            return build_progress_renderable(
                aborting=self._aborting,
                replaying=self._replaying,
                replay_queued=len(self._replay_buffer),
                live=self._live_renderable,
                status=self._transient_status,
                jobs=[],
            )

    def _divider_text(self, width: int) -> Text:
        with self._lock:
            aborting = self._aborting
            queued_count = len(self._queued_prompts)
            submit_mode = self._submit_mode
            turn_running = self._turn_running
        pending = getattr(self.rt, "pending_images", None)
        attachments = len(pending) if isinstance(pending, list) else 0
        return format_divider_text(
            width=width,
            aborting=aborting,
            queued_count=queued_count,
            submit_mode=submit_mode,
            turn_running=turn_running,
            attachments=attachments,
        )

    def _invalidate(self) -> None:
        self._schedule_paint()

    def _refresh_bg_count(self) -> None:
        count, jobs = query_running_bash(self.rt)
        sig = tuple(
            (
                j.get("pid"),
                j.get("kind"),
                j.get("command"),
                j.get("description"),
                j.get("schedule"),
                j.get("started_at"),
            )
            for j in jobs
        )
        with self._lock:
            changed = count != self._bg_count or sig != getattr(self, "_bg_jobs_sig", ())
            self._bg_count = count
            self._bg_jobs = jobs
            self._bg_jobs_sig = sig
        if changed:
            self._invalidate()

    def set_live_renderable(self, renderable: Any | None) -> None:
        with self._lock:
            self._live_renderable = renderable
        self._invalidate()

    def set_transient_status(self, status: Any | None) -> None:
        with self._lock:
            self._transient_status = status
        self._invalidate()

    def toggle_submit_mode(self) -> str:
        with self._lock:
            self._submit_mode = "queue" if self._submit_mode == "steer" else "steer"
            mode = self._submit_mode
        self._invalidate()
        return mode

    def apply_theme(self, name: str) -> str:
        self._theme_name = name
        set_active_palette(palette_for_name(name))
        self._invalidate()
        return name

    async def ask(self, modal: NativeModal) -> Any:
        """Push an inline modal and await its dismissal."""
        loop = asyncio.get_running_loop()
        fut = modal.attach(self, loop)
        self._modal_stack.append(modal)
        self._schedule_paint()
        try:
            return await fut
        finally:
            if modal in self._modal_stack:
                self._modal_stack.remove(modal)
            self._schedule_paint()

    # -- Workers, turns, ticks, resize ------------------------------------

    def _on_app_thread(self) -> bool:
        return self._app_thread is not None and threading.get_ident() == self._app_thread

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        assert self._loop is not None
        task = self._loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _get_worker_lock(self) -> asyncio.Lock:
        if self._worker_lock is None:
            self._worker_lock = asyncio.Lock()
        return self._worker_lock

    def _launch_worker(self, fn: Callable[[], Awaitable[None] | None]) -> None:
        self._spawn(self._run_worker(fn, use_lock=True))

    def _launch_immediate(self, fn: Callable[[], Awaitable[None] | None]) -> None:
        self._spawn(self._run_worker(fn, use_lock=False))

    async def _run_worker(self, fn: Callable[[], Awaitable[None] | None], *, use_lock: bool) -> None:
        try:
            if use_lock:
                async with self._get_worker_lock():
                    res = fn()
                    if inspect.isawaitable(res):
                        await res
            else:
                res = fn()
                if inspect.isawaitable(res):
                    await res
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("NativeDock worker failed")

    async def _tick_loop(self) -> None:
        while self._stop_event is not None and not self._stop_event.is_set():
            await asyncio.sleep(0.1)
            if self._modal_stack:
                if self._modal_stack[-1].on_tick():
                    self._schedule_paint()
            elif self._turn_running or self._aborting or self._transient_status is not None:
                refresh_tick(cast("DockHost", self))

    async def _bg_watcher_loop(self) -> None:
        await run_bg_watcher_loop(cast("DockHost", self))

    async def _replay_and_drain(self) -> None:
        await replay_and_drain(cast("DockHost", self))

    async def _handle_submitted_idle(self, text: str) -> None:
        await handle_submitted_idle(cast("DockHost", self), text, active_printer=_active_printer())

    async def _execute_dock_turn(self) -> None:
        await execute_dock_turn(cast("DockHost", self), active_printer=_active_printer())

    def abort_turn(self) -> None:
        with self._lock:
            if not self._turn_running:
                return
            self._aborting = True
        signal_abort_turn(self.rt, self._abort_event, self._turn_task, self._loop)
        self._invalidate()

    def _notify(self, title: str, body: str = "") -> None:
        if getattr(self.rt, "plain_output", False) or not getattr(self.rt, "notifications", True):
            return
        from quartz.tui.notify import notify_desktop

        notify_desktop(title, body, enabled=True)

    def _printer(self) -> Any:
        return _active_printer()

    def _on_resize(self) -> None:
        width, height = self._refresh_terminal_dims()
        rebuilt = self._renderer.rebuild_scrollback(width)
        if not rebuilt and self._renderer.cursor_row >= height:
            rebuilt = self._renderer.rebuild_scrollback(width, force=True)
        self._paint_now(force=not rebuilt)
