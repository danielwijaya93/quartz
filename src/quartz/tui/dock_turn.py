"""Turn execution and background-job watcher helpers for the text dock."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol

from rich.text import Text

from quartz import herdr
from quartz.core.background import (
    drain_runtime_bash_events,
    has_pending_kernel_events,
    interrupt_kernel,
    is_bash_notice_text,
    wait_kernel_event,
)
from quartz.core.background import (
    query_running_bash as query_running_bash,
)
from quartz.core.images import build_user_content, extract_inline_media_mentions
from quartz.core.providers_service import discovered_input_modalities
from quartz.tui.palette import active_palette
from quartz.tui.render import (
    TurnProgressTracker,
    _format_turn_timing,
    console,
    render_user_prompt,
)

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

logger = logging.getLogger(__name__)


class DockHost(Protocol):
    """Minimal dock interface required by turn and background-watcher helpers."""

    rt: AgentRuntime
    _lock: threading.RLock
    _stop_event: asyncio.Event | None
    _abort_event: asyncio.Event | None
    _worker_lock: asyncio.Lock | None
    _steering_queue: asyncio.Queue[str]
    _turn_running: bool
    _aborting: bool
    _queued_prompts: list[str]
    _bg_count: int
    _bg_jobs: list[dict[str, Any]]
    _transient_status: Any | None
    _active_tracker: Any | None
    _turn_task: asyncio.Task[None] | None
    _shell_task: asyncio.Task[Any] | None
    _replaying: bool
    _replay_buffer: list[str]

    @property
    def modal_open(self) -> bool: ...

    @property
    def terminal_width(self) -> int: ...

    def exit(self) -> None: ...
    def set_live_renderable(self, renderable: Any | None) -> None: ...
    def set_command_output(self, items: list[Any] | None) -> None: ...
    def _refresh_bg_count(self) -> None: ...
    def _invalidate(self) -> None: ...
    def _notify(self, title: str, body: str = "") -> None: ...
    def _launch_worker(self, fn: Callable[[], Awaitable[None] | None]) -> None: ...
    async def _handle_submitted_idle(self, text: str) -> None: ...
    async def _execute_dock_turn(self) -> None: ...
    async def _run_slash_command_async(self, text: str) -> None: ...


async def _execute_slash_command(dock: DockHost, text: str) -> bool | None:
    """Run one slash command, routing its output to the dock's transient command pane."""
    from quartz.tui.command_modals import _handle_slash_command_async
    from quartz.tui.render import capture_command_output

    with capture_command_output() as captured:
        cmd_res = await _handle_slash_command_async(dock.rt, text)
    if cmd_res is not None:
        setter = getattr(dock, "set_command_output", None)
        if callable(setter):
            setter(captured or None)
    return cmd_res


async def handle_submitted_idle(dock: DockHost, text: str, *, active_printer: Any) -> None:
    """Handle idle user input: run a slash/shell command or append user message and start a turn."""
    cmd_res = await _execute_slash_command(dock, text)
    if cmd_res is True:
        dock.exit()
        return
    if cmd_res is False:
        dock._refresh_bg_count()
        dock._invalidate()
        return

    from quartz.core.shell_command import parse_shell_command

    if parse_shell_command(text) is not None:
        setter = getattr(dock, "set_command_output", None)
        if callable(setter):
            setter(None)
        await run_shell_command_async(dock, text, active_printer=active_printer)
        return

    setter = getattr(dock, "set_command_output", None)
    if callable(setter):
        setter(None)
    active_printer.block(render_user_prompt(text, width=dock.terminal_width))

    try:
        allowed_mods = discovered_input_modalities(getattr(dock.rt, "provider_name", ""), getattr(dock.rt, "model", ""))
        inline_images = extract_inline_media_mentions(text, dock.rt.cwd, allowed_modalities=allowed_mods)
    except (OSError, ValueError) as exc:
        active_printer.block(Text(f"Error: {exc}", style=active_palette().error))
        dock._invalidate()
        return

    attached_images = [*dock.rt.pending_images, *inline_images]
    pending_before = list(dock.rt.pending_images)
    dock.rt.pending_images.clear()
    from quartz.core.prompt import expand_skill_prompt
    from quartz.core.session_naming import emit_session_title

    expanded_text, _ = expand_skill_prompt(text, cwd=dock.rt.cwd)
    msgs_before = len(dock.rt.messages)
    dock.rt.messages.append({"role": "user", "content": build_user_content(expanded_text, attached_images)})
    emit_session_title(dock.rt.active_session, dock.rt.messages)
    dock_any: Any = dock
    dock_any._last_submitted_draft = (text, pending_before, msgs_before)
    await dock._execute_dock_turn()


def _restore_failed_draft(dock: DockHost) -> None:
    """Pop an unanswered user message and restore the draft + attachments after an early turn error."""
    last_draft = getattr(dock, "_last_submitted_draft", None)
    if not (isinstance(last_draft, tuple) and len(last_draft) == 3):
        return
    raw_text, saved_pending, msgs_before = last_draft
    if len(dock.rt.messages) != msgs_before + 1 or dock.rt.messages[-1].get("role") != "user":
        return
    dock.rt.messages.pop()
    if saved_pending and not dock.rt.pending_images:
        dock.rt.pending_images.extend(saved_pending)
    editor = getattr(dock, "input", None)
    if editor is not None and not str(getattr(editor, "text", "")).strip():
        editor.load_text(raw_text)
        editor.move_cursor(editor.document.end)


def _error_recovery_hint(err_msg: str) -> str:
    err_low = err_msg.lower()
    if "auth" in err_low or "401" in err_low or "credential" in err_low or "api key" in err_low:
        return "\nHint: check credentials with /login."
    if "context" in err_low and ("overflow" in err_low or "length" in err_low or "limit" in err_low):
        return "\nHint: run /compact to free context."
    return ""


async def execute_dock_turn(dock: DockHost, *, active_printer: Any) -> None:
    """Run one interactive agent turn with live dock progress and steering support."""
    if dock._abort_event is None:
        dock._abort_event = asyncio.Event()
    dock._abort_event.clear()
    while not dock._steering_queue.empty():
        with contextlib.suppress(asyncio.QueueEmpty):
            dock._steering_queue.get_nowait()

    tracker = TurnProgressTracker(
        console,
        active_printer,
        verbose=dock.rt.verbose,
        plain_output=dock.rt.plain_output,
        live_renderer=dock.set_live_renderable,
    )
    with dock._lock:
        dock._turn_running = True
        dock._aborting = False
        dock._active_tracker = tracker
        dock._turn_task = asyncio.current_task()
    herdr.working()
    dock._invalidate()

    def _on_steering(msg: str) -> None:
        tracker.refresh()
        tracker.clear_steering_messages()
        preview = msg[:60] + ("..." if len(msg) > 60 else "")
        active_printer.block(Text(f"[steered] {preview}", style=active_palette().accent))

    should_drain_queued = False
    final_state: tuple[str, str | None] = ("idle", None)
    try:
        from quartz.core.turn import TurnStatus, run_interactive_turn
        from quartz.tui.turn_view import make_turn_view

        view = make_turn_view(dock.rt, tracker=tracker, on_steering=_on_steering)
        outcome = await run_interactive_turn(
            dock.rt,
            view,
            abort_event=dock._abort_event,
            steering_queue=dock._steering_queue,
        )
        if outcome.status is TurnStatus.ABORTED:
            active_printer.block(Text("Aborted (Esc).", style=active_palette().warning))
        elif outcome.status is TurnStatus.INTERRUPTED:
            active_printer.block(Text("Interrupted.", style=active_palette().warning))
        elif outcome.status is TurnStatus.ERROR:
            err_msg = str(outcome.error or "An error occurred")
            hint = _error_recovery_hint(err_msg)
            active_printer.block(Text(f"Error: {outcome.error}{hint}", style=active_palette().error))
            _restore_failed_draft(dock)
            dock._notify("Quartz: Turn failed", err_msg)
            final_state = ("error", err_msg)
        else:
            timing = _format_turn_timing(
                outcome.elapsed_s,
                dock.rt.total_elapsed_s,
                dock.rt.turn_count,
                completion_tokens=outcome.completion_tokens,
            )
            active_printer.block(Text(timing, style="dim"))
            done_msg = f"Completed in {outcome.elapsed_s:.1f}s"
            dock._notify("Quartz: Turn finished", done_msg)
            final_state = ("done", done_msg)
            should_drain_queued = True
            from quartz.core.session_naming import schedule_auto_name

            schedule_auto_name(dock.rt)
    except asyncio.CancelledError:
        active_printer.block(Text("Aborted (Esc).", style=active_palette().warning))
    finally:
        dock_any: Any = dock
        dock_any._last_submitted_draft = None
        dock_any._last_turn_end_ts = time.monotonic()
        tracker.close()
        with dock._lock:
            dock._turn_running = False
            dock._aborting = False
            dock._active_tracker = None
            dock._turn_task = None
        if final_state[0] == "done":
            herdr.done(final_state[1])
        elif final_state[0] == "error":
            herdr.error(final_state[1])
        else:
            herdr.idle()
        dock.set_live_renderable(None)
        dock._refresh_bg_count()
        combined_queued: str | None = None
        if should_drain_queued:
            with dock._lock:
                if dock._queued_prompts:
                    combined_queued = "\n\n".join(dock._queued_prompts)
                    dock._queued_prompts.clear()
        dock._invalidate()
        if combined_queued:
            dock._launch_worker(lambda: dock._handle_submitted_idle(combined_queued))


def _bash_notice_summary(notice: str) -> str:
    """Return a short one-line summary from bash notice header line(s) only."""
    headers = [line.strip() for line in notice.splitlines() if is_bash_notice_text(line)]
    if not headers:
        return "Background job finished"
    if len(headers) == 1:
        return headers[0]
    return f"{headers[0]} (+{len(headers) - 1} more)"


async def run_bg_watcher_loop(dock: DockHost) -> None:
    """Watch for completed background bash jobs while idle and trigger follow-up turns.

    Uses event-driven ``wait_kernel_event(timeout=None)`` raced against
    ``stop_event.wait()`` so an idle dock performs zero polling wakeups and
    only refreshes job counts when an actual wakeup occurs.
    """
    if dock._stop_event is None:
        dock._stop_event = asyncio.Event()
    if dock._worker_lock is None:
        dock._worker_lock = asyncio.Lock()
    stop_event = dock._stop_event
    dock._refresh_bg_count()

    while not stop_event.is_set():
        with dock._lock:
            busy = dock._turn_running or dock.modal_open or getattr(dock, "_replaying", False)
            turn_task = getattr(dock, "_turn_task", None)

        pending = False
        try:
            pending = has_pending_kernel_events(dock.rt)
        except asyncio.CancelledError:
            break
        except Exception:
            pending = False

        if pending:
            if not busy and not dock._worker_lock.locked():
                async with dock._worker_lock:
                    notice = drain_runtime_bash_events(dock.rt)
                    if notice:
                        title = (
                            "Quartz: Cron triggered"
                            if notice.lstrip().startswith("[cron")
                            else "Quartz: Background job finished"
                        )
                        dock._notify(title, _bash_notice_summary(notice))
                        await dock._execute_dock_turn()
                dock._refresh_bg_count()
                continue
            # Events are pending while a turn/modal/worker lock is active.
            # Prefer awaiting the active turn task rather than timer-polling.
            if turn_task is not None and not turn_task.done():
                stop_task = asyncio.create_task(stop_event.wait())
                try:
                    _done, pending_tasks = await asyncio.wait(
                        {stop_task, turn_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                except asyncio.CancelledError:
                    stop_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await stop_task
                    break
                if stop_task in pending_tasks:
                    stop_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await stop_task
            else:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=0.25)
            continue

        # Idle (no pending events): park on stop_event vs wait_kernel_event(timeout=None).
        stop_task = asyncio.create_task(stop_event.wait())
        event_task = asyncio.create_task(wait_kernel_event(dock.rt, timeout=None))
        try:
            done, pending_tasks = await asyncio.wait(
                {stop_task, event_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            for t in (stop_task, event_task):
                if not t.done():
                    t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.gather(stop_task, event_task, return_exceptions=True)
            break

        for t in pending_tasks:
            t.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)

        if stop_task in done or stop_event.is_set():
            break

        has_events = False
        try:
            has_events = bool(event_task.result())
        except Exception:
            has_events = False
        dock._refresh_bg_count()
        if not has_events:
            is_closed = getattr(dock.rt.kernel, "_is_wait_closed", None)
            if callable(is_closed) and is_closed():
                break
            # Avoid tight spinning if a kernel returns False without closing.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=0.25)


def refresh_tick(dock: DockHost) -> None:
    """Tick the active turn tracker or refresh transient dock status once."""
    dock._refresh_bg_count()
    with dock._lock:
        turn_running = dock._turn_running
        tracker = dock._active_tracker
        has_status = dock._transient_status is not None
    if turn_running:
        if tracker is not None:
            tracker.tick()
        else:
            dock._invalidate()
    elif has_status:
        dock._invalidate()


def signal_abort_turn(
    rt: AgentRuntime,
    abort_event: asyncio.Event | None,
    turn_task: asyncio.Task[None] | None,
    loop: asyncio.AbstractEventLoop | None,
) -> None:
    """Signal the active turn's abort event, task cancellation, and kernel interrupt."""

    def _signal() -> None:
        if abort_event is not None:
            abort_event.set()
        if turn_task is not None and not turn_task.done():
            turn_task.cancel()

    if loop is not None and loop.is_running() and not loop.is_closed():
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            _signal()
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_signal)
    elif abort_event is not None:
        abort_event.set()
    interrupt_kernel(rt)


async def run_slash_command_async(dock: DockHost, text: str) -> None:
    """Run one slash command natively on the event loop without the worker lock."""
    if await _execute_slash_command(dock, text) is True:
        dock.exit()
        return
    dock._refresh_bg_count()
    dock._invalidate()


async def run_shell_command_async(dock: DockHost, text: str, *, active_printer: Any | None = None) -> None:
    """Run one local `!command` natively on the event loop."""
    from quartz.tui.shell_runner import handle_shell_command_async

    task = asyncio.current_task()
    with dock._lock:
        dock._shell_task = task
    try:
        await handle_shell_command_async(dock.rt, text, active_printer=active_printer)
    finally:
        with dock._lock:
            if getattr(dock, "_shell_task", None) is task:
                dock._shell_task = None
    dock._refresh_bg_count()
    dock._invalidate()


async def replay_and_drain(dock: DockHost) -> None:
    """Paint a resumed session in slices, then drain submissions buffered meanwhile.

    Submissions typed during replay wait in ``dock._replay_buffer`` (see
    ``TextualDock.submit_input``) so they land after the restored history
    instead of inside it. Slash commands drain through the normal command
    path; plain text becomes a turn via ``_handle_submitted_idle``.
    """
    try:
        from quartz.tui.replay import _areplay_session

        await _areplay_session(
            dock.rt.messages,
            dock.rt.cell_history,
            verbose=dock.rt.verbose,
        )
    finally:
        with dock._lock:
            dock._replaying = False
            buffered, dock._replay_buffer = dock._replay_buffer, []
        from quartz.core.commands import COMMAND_REGISTRY

        for text in buffered:
            if dock._stop_event is not None and dock._stop_event.is_set():
                break
            cmd = COMMAND_REGISTRY.lookup(text)
            if cmd is not None and cmd.immediate:
                await dock._run_slash_command_async(text)
            else:
                lock = dock._worker_lock
                if lock is None:
                    lock = asyncio.Lock()
                    dock._worker_lock = lock
                async with lock:
                    if cmd is not None:
                        await dock._run_slash_command_async(text)
                    else:
                        await dock._handle_submitted_idle(text)
            if dock._stop_event is not None and dock._stop_event.is_set():
                break
    dock._invalidate()
