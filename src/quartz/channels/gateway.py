"""Channel Gateway engine: routes inbound messages to lazy per-thread Quartz runtimes."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import mimetypes
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quartz.bootstrap import BootstrapOptions, build_runtime
from quartz.channels.format import (
    format_inbound_prompt,
    is_no_reply,
    normalize_session_title,
    render_markdown_html,
)
from quartz.channels.guard import ControlIntent, InboundGuard
from quartz.channels.store import ChannelStore
from quartz.channels.types import ChannelAdapter, InboundMessage, OutboundAttachment, OutboundReply
from quartz.core.background import drain_runtime_bash_events, running_bash_count
from quartz.core.images import build_user_content
from quartz.core.loop import AbortSignal, SteeringQueue
from quartz.core.runtime import AgentRuntime
from quartz.core.turn import TurnStatus, TurnView, run_interactive_turn
from quartz.errors import SessionLockedError
from quartz.kernel.base import CellResult
from quartz.media import MEDIA_MIME_TYPES, MediaAttachment, load_media_file

logger = logging.getLogger(__name__)

__all__ = [
    "ChannelGateway",
    "ChannelTurnView",
    "GatewayConfig",
    "RuntimeFactory",
    "ThreadActor",
]

type RuntimeFactory = Callable[..., AgentRuntime]


@dataclasses.dataclass(frozen=True, slots=True)
class GatewayConfig:
    """Operational settings for `ChannelGateway`."""

    cwd: Path
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    idle_timeout_s: float = 1800.0
    catchup_interval_s: float = 300.0
    max_replies_per_hour: int = 10


def _build_bootstrap_options(config: GatewayConfig, resume_id: str | None) -> BootstrapOptions:
    return BootstrapOptions(
        cwd=config.cwd,
        provider=config.provider,
        model=config.model,
        effort=config.effort,
        resume_id=resume_id,
        channel=True,
        shared_host_mcp=True,
    )


def _default_runtime_factory(config: GatewayConfig) -> RuntimeFactory:
    def _factory(*, resume_id: str | None = None) -> AgentRuntime:
        rt, _ = build_runtime(_build_bootstrap_options(config, resume_id))
        return rt

    return _factory


def _running_cron_count(rt: AgentRuntime) -> int:
    fn = getattr(rt.kernel, "running_cron_count", None)
    if not callable(fn):
        return 0
    try:
        return int(fn())
    except Exception:
        return 0


def _acquire_session_lock(rt: AgentRuntime) -> Any:
    acquire = getattr(rt.active_session, "acquire_lock", None)
    if not callable(acquire):
        return None
    try:
        return acquire()
    except SessionLockedError:
        raise
    except Exception:
        logger.debug("Session lock acquisition failed", exc_info=True)
        return None


def _release_session_lock(lock_handle: Any) -> None:
    if lock_handle is None:
        return
    release = getattr(lock_handle, "release", None)
    close = getattr(lock_handle, "close", None)
    try:
        if callable(release):
            release()
        elif callable(close):
            close()
        elif hasattr(lock_handle, "__exit__"):
            lock_handle.__exit__(None, None, None)
    except Exception:
        logger.debug("Session lock release failed", exc_info=True)


def _guess_content_type(path: Path, explicit: str | None = None) -> str:
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _file_entry_to_attachment(entry: Any) -> OutboundAttachment | None:
    if not isinstance(entry, dict):
        return None
    raw_path = entry.get("path")
    if not raw_path:
        return None
    resolved = Path(str(raw_path)).expanduser().resolve()
    if not resolved.is_file():
        return None
    filename = str(entry.get("name") or resolved.name)
    content_type = _guess_content_type(resolved, entry.get("mime_type"))
    return OutboundAttachment(path=resolved, filename=filename, content_type=content_type)


class ChannelTurnView(TurnView):
    """Captures only the final assistant text and attached files produced during a turn."""

    def __init__(self) -> None:
        super().__init__()
        self._turn_text_parts: list[str] = []
        self._attached_paths: list[OutboundAttachment] = []
        self._seen_paths: set[Path] = set()

    def reset(self) -> None:
        self._turn_text_parts.clear()
        self._attached_paths.clear()
        self._seen_paths.clear()
        self.streamed_any[0] = False

    def on_text_delta(self, text: str) -> None:
        if text:
            self._turn_text_parts.append(text)
            self.streamed_any[0] = True

    def on_tool_call(self, tool_call_id: str, code: str) -> None:
        del tool_call_id, code
        # Narration before an ipython tool call is intermediate, not the final reply.
        self._turn_text_parts.clear()

    def on_tool_result(self, tool_call_id: str, cell: CellResult) -> None:
        del tool_call_id
        for entry in getattr(cell, "files", None) or ():
            att = _file_entry_to_attachment(entry)
            if att is not None and att.path not in self._seen_paths:
                self._seen_paths.add(att.path)
                self._attached_paths.append(att)

    def show_final(self, answer: str) -> None:
        if not self._turn_text_parts and answer:
            self._turn_text_parts.append(answer)

    @property
    def final_text(self) -> str:
        """Return the final user-facing reply text for this turn."""
        return "".join(self._turn_text_parts).strip()

    @property
    def attachments(self) -> tuple[OutboundAttachment, ...]:
        """Return deduplicated outbound attachments collected during this turn."""
        return tuple(self._attached_paths)


def _load_media_if_supported(path: Path) -> MediaAttachment | None:
    if path.suffix.lower() not in MEDIA_MIME_TYPES:
        return None
    try:
        return load_media_file(path)
    except (ValueError, OSError):
        logger.debug("Could not load %s as media; falling back to path reference", path, exc_info=True)
        return None


def _ensure_inbound_dir(scratch_dir: Path | None, cwd: Path) -> Path:
    dest = (scratch_dir / "inbound") if scratch_dir is not None else (cwd / ".quartz_inbound")
    dest.mkdir(parents=True, exist_ok=True)
    return dest


class ThreadActor:
    """Lazy per-thread actor owning one `AgentRuntime`, inbox queue, and idle timer."""

    def __init__(
        self,
        *,
        channel: str,
        thread_id: str,
        adapter: ChannelAdapter,
        store: ChannelStore,
        guard: InboundGuard,
        config: GatewayConfig,
        runtime_factory: RuntimeFactory,
        loop_fn: Any = None,
    ) -> None:
        self.channel = channel
        self.thread_id = thread_id
        self.adapter = adapter
        self.store = store
        self.guard = guard
        self.config = config
        self._runtime_factory = runtime_factory
        self._loop_fn = loop_fn

        self.runtime: AgentRuntime | None = None
        self._lock_handle: Any = None
        self._inbox: asyncio.Queue[InboundMessage] = asyncio.Queue()
        self._steering: SteeringQueue | None = None
        self._abort: AbortSignal | None = None
        self._turn_in_progress = False
        self._task: asyncio.Task[None] | None = None
        self._last_reply_to: str | None = None
        self._last_sender: str | None = None
        self._subject = ""
        self._last_activity = time.monotonic()

    def enqueue(self, msg: InboundMessage) -> None:
        """Accept an inbound message, steering/aborting mid-turn or queueing for the worker."""
        self._last_reply_to = msg.message_id
        self._last_sender = msg.sender
        if msg.subject.strip():
            self._subject = msg.subject.strip()
        self._last_activity = time.monotonic()

        if self._turn_in_progress:
            if self.guard.classify_mid_turn(msg.text) is ControlIntent.ABORT and self._abort is not None:
                self._abort.trigger("user cancelled via channel")
                return
            if self._steering is not None:
                self._steering.put_nowait(format_inbound_prompt(msg))
                return

        self._inbox.put_nowait(msg)
        self._ensure_worker()

    def _ensure_worker(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(
                self._run_loop(),
                name=f"channel-actor-{self.channel}-{self.thread_id}",
            )

    def _can_evict(self) -> bool:
        if not self._inbox.empty() or self._turn_in_progress:
            return False
        if self.runtime is None:
            return True
        return running_bash_count(self.runtime) == 0 and _running_cron_count(self.runtime) == 0

    async def _wait_for_work(self) -> tuple[bool, InboundMessage | None]:
        """Wait for inbox activity, kernel events, or idle timeout.

        Returns ``(should_continue, next_message)`` without re-queueing popped messages.
        """
        remaining = max(0.0, (self._last_activity + self.config.idle_timeout_s) - time.monotonic())
        wait_timeout = min(remaining, 0.25) if self.runtime is not None else remaining
        inbox_task: asyncio.Task[InboundMessage] = asyncio.create_task(self._inbox.get())
        wait_tasks: list[asyncio.Task[Any]] = [inbox_task]
        kernel_task: asyncio.Task[bool] | None = None
        if self.runtime is not None:
            kernel_task = asyncio.create_task(self.runtime.kernel.wait_event(timeout=max(0.01, wait_timeout)))
            wait_tasks.append(kernel_task)

        done, pending = await asyncio.wait(
            wait_tasks,
            timeout=remaining if self.runtime is None else None,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in pending:
            with contextlib.suppress(asyncio.CancelledError):
                await task

        if inbox_task in done:
            return True, inbox_task.result()
        if kernel_task is not None and kernel_task in done and kernel_task.result():
            return True, None

        idle_elapsed = (time.monotonic() - self._last_activity) >= self.config.idle_timeout_s
        return (not (idle_elapsed and self._can_evict())), None

    async def _run_loop(self) -> None:
        while True:
            if not self._inbox.empty():
                msg = self._inbox.get_nowait()
                await self._handle_inbound_message(msg)
                self._last_activity = time.monotonic()
                continue
            if self.runtime is not None and self.runtime.kernel.has_pending_events():
                await self._handle_kernel_events()
                self._last_activity = time.monotonic()
                continue
            should_continue, next_msg = await self._wait_for_work()
            if next_msg is not None:
                await self._handle_inbound_message(next_msg)
                self._last_activity = time.monotonic()
                continue
            if not should_continue:
                await self._park_runtime()
                return

    async def _ensure_runtime(self, subject: str) -> tuple[AgentRuntime, bool]:
        """Load or resume the thread's runtime. Return ``(runtime, is_first_turn)``."""
        if self.runtime is not None:
            return self.runtime, False

        existing = await asyncio.to_thread(self.store.get_thread, self.channel, self.thread_id)
        resume_id = existing.session_id if existing is not None else None
        rt = await asyncio.to_thread(self._runtime_factory, resume_id=resume_id)
        is_first_turn = existing is None
        if is_first_turn:
            title = normalize_session_title(subject)
            set_name = getattr(rt.active_session, "set_name", None)
            if callable(set_name):
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(set_name, title)
            await asyncio.to_thread(
                self.store.upsert_thread,
                self.channel,
                self.thread_id,
                rt.active_session.id,
                title,
                status="idle",
            )
        try:
            self._lock_handle = await asyncio.to_thread(_acquire_session_lock, rt)
        except Exception:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(rt.kernel.close)
            raise
        self.runtime = rt
        return rt, is_first_turn

    async def _park_runtime(self) -> None:
        rt = self.runtime
        lock_handle = self._lock_handle
        self.runtime = None
        self._lock_handle = None
        if rt is not None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(rt.persist)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(rt.kernel.close)
        if lock_handle is not None:
            await asyncio.to_thread(_release_session_lock, lock_handle)

    async def _download_attachments(
        self,
        rt: AgentRuntime,
        msg: InboundMessage,
    ) -> tuple[list[MediaAttachment], list[Path]]:
        if not msg.attachments:
            return [], []
        dest_dir = await asyncio.to_thread(_ensure_inbound_dir, rt.scratch_dir, self.config.cwd)
        media_atts: list[MediaAttachment] = []
        file_paths: list[Path] = []
        for att in msg.attachments:
            try:
                saved = await self.adapter.download_attachment(msg, att, dest_dir)
            except Exception:
                logger.warning("Failed downloading attachment %s", att.filename, exc_info=True)
                continue
            if saved is None:
                continue
            media = await asyncio.to_thread(_load_media_if_supported, saved)
            if media is not None:
                media_atts.append(media)
            else:
                file_paths.append(saved)
        return media_atts, file_paths

    async def _handle_inbound_message(self, msg: InboundMessage) -> None:
        try:
            rt, is_first_turn = await self._ensure_runtime(msg.subject)
            media_atts, extra_files = await self._download_attachments(rt, msg)
            prompt_text = format_inbound_prompt(
                msg,
                downloaded_files=extra_files or None,
                is_first_turn=is_first_turn,
            )
            rt.messages.append({"role": "user", "content": build_user_content(prompt_text, media_atts)})
            await self._execute_turn(
                rt,
                in_reply_to=msg.message_id,
                recipient=msg.sender,
                subject=msg.subject or self._subject,
            )
            await asyncio.to_thread(self.store.update_inbound_status, self.channel, msg.message_id, "processed")
            with contextlib.suppress(Exception):
                await self.adapter.mark_processed(msg)
        except Exception as exc:
            logger.exception("Unhandled error handling inbound message %s", msg.message_id)
            await asyncio.to_thread(self.store.update_inbound_status, self.channel, msg.message_id, "error")
            await self._send_rate_limited(
                in_reply_to=msg.message_id,
                recipient=msg.sender,
                subject=msg.subject or self._subject,
                text=(
                    f"Quartz hit an error while handling this thread: {exc}\n\n"
                    "Your message is saved; reply here to retry."
                ),
            )

    async def _handle_kernel_events(self) -> None:
        rt = self.runtime
        if rt is None:
            return
        notice = drain_runtime_bash_events(rt)
        if not notice:
            return
        await self._execute_turn(
            rt,
            in_reply_to=self._last_reply_to,
            recipient=self._last_sender,
            subject=self._subject,
        )

    async def _execute_turn(
        self,
        rt: AgentRuntime,
        *,
        in_reply_to: str | None,
        recipient: str | None,
        subject: str,
    ) -> None:
        view = ChannelTurnView()
        abort = AbortSignal()
        steering = SteeringQueue()
        self._abort = abort
        self._steering = steering
        self._turn_in_progress = True
        await asyncio.to_thread(
            self.store.set_thread_status,
            self.channel,
            self.thread_id,
            "working",
            last_message_id=in_reply_to,
        )
        try:
            outcome = await run_interactive_turn(
                rt,
                view,
                abort_event=abort,
                steering_queue=steering,
                loop_fn=self._loop_fn,
            )
        finally:
            self._turn_in_progress = False
            self._abort = None
            self._steering = None
            await asyncio.to_thread(
                self.store.set_thread_status,
                self.channel,
                self.thread_id,
                "idle",
            )

        await self._deliver_outcome(
            outcome.status,
            outcome.error,
            view,
            in_reply_to=in_reply_to,
            recipient=recipient,
            subject=subject,
        )

    async def _deliver_outcome(
        self,
        status: TurnStatus,
        error: BaseException | None,
        view: ChannelTurnView,
        *,
        in_reply_to: str | None,
        recipient: str | None,
        subject: str,
    ) -> None:
        if status is TurnStatus.OK:
            final_text = view.final_text
            attachments = view.attachments
            if is_no_reply(final_text) and not attachments:
                return
            reply_text = "" if is_no_reply(final_text) else final_text
            await self._send_rate_limited(
                in_reply_to=in_reply_to,
                recipient=recipient,
                subject=subject,
                text=reply_text,
                html=render_markdown_html(reply_text) if reply_text else None,
                attachments=attachments,
            )
            return

        if status is TurnStatus.ABORTED:
            await self._send_rate_limited(
                in_reply_to=in_reply_to,
                recipient=recipient,
                subject=subject,
                text="Stopped the current turn as requested.",
            )
            return

        if status is TurnStatus.ERROR:
            await self._send_rate_limited(
                in_reply_to=in_reply_to,
                recipient=recipient,
                subject=subject,
                text=(
                    f"Quartz hit an error while handling this thread: {error}\n\n"
                    "Your message is saved; reply here to retry."
                ),
            )

    async def _send_rate_limited(
        self,
        *,
        in_reply_to: str | None,
        recipient: str | None,
        subject: str,
        text: str,
        html: str | None = None,
        attachments: tuple[OutboundAttachment, ...] = (),
    ) -> None:
        recent = await asyncio.to_thread(
            self.store.count_recent_outbound,
            self.channel,
            self.thread_id,
        )
        decision = self.guard.check_outbound_rate(recent)
        if not decision.allowed:
            logger.warning("Skipping outbound reply for thread %s: %s", self.thread_id, decision.reason)
            return
        reply = OutboundReply(
            thread_id=self.thread_id,
            in_reply_to=in_reply_to,
            text=text,
            html=html,
            attachments=attachments,
            subject=subject or None,
            recipient=recipient,
        )
        provider_id = await self.adapter.send_reply(reply)
        await asyncio.to_thread(
            self.store.record_outbound,
            self.channel,
            self.thread_id,
            in_reply_to,
            provider_id,
        )

    async def shutdown(self) -> None:
        """Cancel the worker loop and persist/close any active runtime cleanly."""
        if self._abort is not None:
            self._abort.trigger("gateway shutting down")
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._park_runtime()


class ChannelGateway:
    """Routes verified inbound messages from a `ChannelAdapter` to per-thread `ThreadActor`s."""

    def __init__(
        self,
        *,
        adapter: ChannelAdapter,
        store: ChannelStore,
        guard: InboundGuard,
        config: GatewayConfig,
        runtime_factory: RuntimeFactory | None = None,
        loop_fn: Any = None,
    ) -> None:
        self.adapter = adapter
        self.store = store
        self.guard = guard
        self.config = config
        self._runtime_factory = runtime_factory or _default_runtime_factory(config)
        self._loop_fn = loop_fn
        self._actors: dict[str, ThreadActor] = {}
        self._stop_event = asyncio.Event()

    def _get_or_create_actor(self, thread_id: str) -> ThreadActor:
        actor = self._actors.get(thread_id)
        if actor is None:
            actor = ThreadActor(
                channel=self.adapter.name,
                thread_id=thread_id,
                adapter=self.adapter,
                store=self.store,
                guard=self.guard,
                config=self.config,
                runtime_factory=self._runtime_factory,
                loop_fn=self._loop_fn,
            )
            self._actors[thread_id] = actor
        return actor

    async def handle_message(self, msg: InboundMessage) -> None:
        """Validate, deduplicate, and dispatch a single inbound message."""
        decision = self.guard.check_inbound(msg)
        if not decision.allowed:
            if decision.action.value != "ignore_self":
                claimed = await asyncio.to_thread(
                    self.store.claim_inbound,
                    msg.channel,
                    msg.message_id,
                    msg.thread_id,
                    msg.sender,
                    status=decision.action.value,
                )
                if claimed:
                    logger.info("Rejected inbound message %s: %s", msg.message_id, decision.reason)
            return

        claimed = await asyncio.to_thread(
            self.store.claim_inbound,
            msg.channel,
            msg.message_id,
            msg.thread_id,
            msg.sender,
            status="queued",
        )
        if not claimed:
            return
        actor = self._get_or_create_actor(msg.thread_id)
        actor.enqueue(msg)

    async def _catchup_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.config.catchup_interval_s)
                return
            except TimeoutError:
                pass
            try:
                await self.adapter.catch_up(self.handle_message)
            except Exception:
                logger.exception("Periodic catch-up failed for channel %s", self.adapter.name)

    async def run(self) -> None:
        """Start catch-up, live stream listening, and periodic reconciliation until stopped."""
        self._stop_event.clear()
        await self.adapter.catch_up(self.handle_message)
        start_task = asyncio.create_task(self.adapter.start(self.handle_message), name="channel-adapter-start")
        catchup_task = asyncio.create_task(self._catchup_loop(), name="channel-catchup-loop")
        stop_task = asyncio.create_task(self._stop_event.wait(), name="channel-stop-wait")
        try:
            done, pending = await asyncio.wait(
                [start_task, catchup_task, stop_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in pending:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for task in done:
                if task is start_task and not task.cancelled():
                    exc = task.exception()
                    if exc is not None:
                        raise exc
        except asyncio.CancelledError:
            for task in (start_task, catchup_task, stop_task):
                task.cancel()
            for task in (start_task, catchup_task, stop_task):
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            raise
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        """Stop listening, park all active thread actors, and close adapter and store."""
        self._stop_event.set()
        actors = list(self._actors.values())
        self._actors.clear()
        for actor in actors:
            await actor.shutdown()
        with contextlib.suppress(Exception):
            await self.adapter.close()
        await asyncio.to_thread(self.store.close)
