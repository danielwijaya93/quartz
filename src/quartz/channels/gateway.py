"""Channel Gateway engine: routes inbound messages to lazy per-thread Quartz runtimes."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import mimetypes
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from quartz.bootstrap import BootstrapOptions, build_runtime
from quartz.channels.format import (
    extract_email_address,
    format_inbound_prompt,
    is_no_reply,
    normalize_session_title,
    render_markdown_html,
)
from quartz.channels.guard import (
    DEFAULT_RATE_LIMIT_REPLIES,
    DEFAULT_RATE_LIMIT_WINDOW_S,
    ControlIntent,
    InboundGuard,
    format_rate_limit_window,
)
from quartz.channels.status_client import (
    ProgressTracker,
    StatusClient,
    format_agent_display_name,
    format_sudo_resolution_prompt,
    spawn_post_turn_approval_watcher,
)
from quartz.channels.store import ChannelStore
from quartz.channels.types import (
    ChannelAdapter,
    InboundAttachment,
    InboundMessage,
    MessageHandler,
    OutboundAttachment,
    OutboundReply,
)
from quartz.core.background import drain_runtime_bash_events, running_bash_count
from quartz.core.images import build_user_content
from quartz.core.loop import AbortSignal, SteeringQueue
from quartz.core.providers_service import discovered_input_modalities
from quartz.core.runtime import AgentRuntime
from quartz.core.session import Session
from quartz.core.turn import TurnStatus, TurnView, run_interactive_turn
from quartz.errors import SessionLockedError, SessionNotFoundError
from quartz.kernel.base import CellResult
from quartz.kernel.detached_jobs import DetachedJobRegistry
from quartz.media import MEDIA_MIME_TYPES, MediaAttachment, load_media_file, modality_for_mime
from quartz.settings import load_settings

logger = logging.getLogger(__name__)

__all__ = [
    "ChannelGateway",
    "ChannelTurnView",
    "GatewayConfig",
    "RuntimeFactory",
    "ThreadActor",
]

type RuntimeFactory = Callable[..., AgentRuntime]


class _SessionBusyInThreadError(SessionLockedError):
    """Raised when another active thread actor in this gateway is using the session."""

    def __init__(self, session_id: str, owner_thread_id: str) -> None:
        super().__init__(f"Session {session_id} is currently busy in email thread {owner_thread_id}")
        self.session_id = session_id
        self.owner_thread_id = owner_thread_id


@dataclasses.dataclass(frozen=True, slots=True)
class GatewayConfig:
    """Operational settings for `ChannelGateway`."""

    cwd: Path
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    idle_timeout_s: float = 1800.0
    catchup_interval_s: float = 300.0
    max_replies_per_hour: int = DEFAULT_RATE_LIMIT_REPLIES
    rate_limit_window_s: float = DEFAULT_RATE_LIMIT_WINDOW_S
    # None resolves per-turn from email_ack_after_seconds in ~/.quartz/config.json (0 disables the ack).
    ack_after_seconds: float | None = None
    # None disables interim segment emails. When set (the acp-direct CLI passes 15s), a
    # completed streamed text segment (e.g. an agy cron progress update) is emailed on the
    # same thread mid-turn after this many quiet seconds with no new streamed text.
    interim_segment_quiet_seconds: float | None = None
    interim_min_interval_seconds: float = 30.0
    process_backlog: bool = False

    def effective_ack_after_seconds(self) -> float:
        """Explicit flag wins; otherwise resolve from settings per turn so config edits apply without a restart."""
        if self.ack_after_seconds is not None:
            return float(self.ack_after_seconds)
        return float(load_settings().email_ack_after_seconds)


def _build_bootstrap_options(config: GatewayConfig, resume_id: str | None) -> BootstrapOptions:
    return BootstrapOptions(
        cwd=config.cwd,
        provider=config.provider,
        model=config.model,
        effort=config.effort,
        resume_id=resume_id,
        # Channel sessions live in the same sessions dir/cwd as terminal ones;
        # stamp them so `quartz -c` (terminal resume-latest) never picks one up.
        origin="channel",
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

    def __init__(self, progress: ProgressTracker | None = None) -> None:
        super().__init__()
        self._progress = progress
        self._turn_text_parts: list[str] = []
        self._attached_paths: list[OutboundAttachment] = []
        self._seen_paths: set[Path] = set()
        self._last_text_at: float = 0.0
        self._pending_len: int = 0
        self._generation: int = 0

    def reset(self) -> None:
        self._turn_text_parts.clear()
        self._attached_paths.clear()
        self._seen_paths.clear()
        self.streamed_any[0] = False
        self._last_text_at = 0.0
        self._pending_len = 0
        self._generation += 1

    def on_text_delta(self, text: str) -> None:
        if text:
            self._turn_text_parts.append(text)
            self._pending_len += len(text)
            self._last_text_at = time.monotonic()
            if text.strip():
                self.streamed_any[0] = True

    def on_tool_call(self, tool_call_id: str, code: str) -> None:
        if self._progress is not None:
            self._progress.record_tool_call(tool_call_id, code)
        # Narration before an ipython tool call is intermediate, not the final reply.
        self._turn_text_parts.clear()
        self.streamed_any[0] = False
        self._last_text_at = 0.0
        self._pending_len = 0
        self._generation += 1

    def on_steering(self, text: str) -> None:
        del text
        # Abandoned partial text before mid-turn steering is not the final reply.
        self._turn_text_parts.clear()
        self.streamed_any[0] = False
        self._last_text_at = 0.0
        self._pending_len = 0
        self._generation += 1

    def on_tool_result(self, tool_call_id: str, cell: CellResult) -> None:
        if self._progress is not None:
            out_parts = [
                str(getattr(cell, "stdout", "") or ""),
                str(getattr(cell, "stderr", "") or ""),
                str(getattr(cell, "result", "") or ""),
            ]
            combined = "\n".join(p for p in out_parts if p)
            ok = not bool(getattr(cell, "error", None))
            self._progress.record_tool_result(tool_call_id, ok=ok, output=combined)
        for entry in getattr(cell, "files", None) or ():
            att = _file_entry_to_attachment(entry)
            if att is not None and att.path not in self._seen_paths:
                self._seen_paths.add(att.path)
                self._attached_paths.append(att)

    def show_final(self, answer: str) -> None:
        if not self.final_text and answer:
            self._turn_text_parts = [answer]

    @property
    def final_text(self) -> str:
        """Return the final user-facing reply text for this turn."""
        return "".join(self._turn_text_parts).strip()

    @property
    def pending_text(self) -> str:
        """Current streamed-text buffer (cleared on tool call / steering)."""
        return "".join(self._turn_text_parts)

    @property
    def pending_length(self) -> int:
        """Character length of the current streamed-text buffer without joining."""
        return self._pending_len

    @property
    def text_generation(self) -> int:
        """Increments whenever the streamed-text buffer is cleared."""
        return self._generation

    @property
    def last_text_at(self) -> float:
        """Monotonic time of the last streamed text chunk (0 if none current)."""
        return self._last_text_at

    @property
    def attachments(self) -> tuple[OutboundAttachment, ...]:
        """Return deduplicated outbound attachments collected during this turn."""
        return tuple(self._attached_paths)


def _get_allowed_modalities(rt: AgentRuntime) -> set[str]:
    mods = discovered_input_modalities(
        getattr(rt, "provider_name", ""),
        getattr(rt, "model", ""),
    )
    return set(mods) if mods else {"image"}


def _load_media_if_supported(
    path: Path,
    *,
    allowed_modalities: set[str] | frozenset[str] | None = None,
) -> MediaAttachment | None:
    mime = MEDIA_MIME_TYPES.get(path.suffix.lower())
    if mime is None:
        return None
    effective = allowed_modalities if allowed_modalities else {"image"}
    if modality_for_mime(mime) not in effective:
        return None
    try:
        return load_media_file(path)
    except ValueError, OSError:
        logger.debug("Could not load %s as media; falling back to path reference", path, exc_info=True)
        return None


def _session_file_mtime_ns(rt: AgentRuntime) -> int | None:
    session_path = getattr(rt.active_session, "jsonl_path", None)
    if not isinstance(session_path, Path):
        return None
    try:
        return session_path.stat().st_mtime_ns
    except OSError:
        return None


def _reload_session_messages_from_disk(rt: AgentRuntime) -> bool:
    session_path = getattr(rt.active_session, "jsonl_path", None)
    sessions_dir = getattr(rt.active_session, "sessions_dir", None)
    session_id = getattr(rt.active_session, "id", None)
    if not isinstance(session_path, Path) or not session_id or not session_path.is_file():
        return False
    target_dir = sessions_dir if isinstance(sessions_dir, Path) else session_path.parent
    try:
        _loaded, reloaded_messages = Session.load(str(session_id), sessions_dir=target_dir)
    except Exception:
        logger.debug("Could not reload modified session %s from disk", session_id, exc_info=True)
        return False
    rt.messages[:] = reloaded_messages
    return True


def _format_turn_footer(
    session_id: str | None,
    elapsed_s: float,
    *,
    acp_session_id: str | None = None,
) -> str | None:
    dur = f"{elapsed_s:.1f}s" if elapsed_s < 10.0 else f"{round(elapsed_s)}s"
    if acp_session_id:
        return f"session: {acp_session_id} · {dur} · agy -r {acp_session_id}"
    if not session_id:
        return None
    return f"session: {session_id} · {dur} · quartz -r {session_id}"


def _strip_sent_segments(text: str, segments: tuple[str, ...] | list[str]) -> str:
    """Remove each already-emailed interim segment (once) from the final reply text."""
    for segment in segments:
        needle = segment.strip()
        if needle and needle in text:
            text = text.replace(needle, "", 1)
    return text.strip()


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
        last_reply_to: str | None = None,
        last_sender: str | None = None,
        subject: str = "",
        on_parked: Callable[[str], None] | None = None,
        release_session_owner: Callable[[str, ThreadActor], Awaitable[None]] | None = None,
    ) -> None:
        self.channel = channel
        self.thread_id = thread_id
        self.adapter = adapter
        self.store = store
        self.guard = guard
        self.config = config
        self._runtime_factory = runtime_factory
        self._loop_fn = loop_fn
        self._on_parked = on_parked
        self._release_session_owner = release_session_owner

        self.runtime: AgentRuntime | None = None
        self._active_session_id: str | None = None
        self._last_session_mtime_ns: int | None = None
        self._park_lock = asyncio.Lock()
        self._handling_message = False
        self._inbox: asyncio.Queue[InboundMessage] = asyncio.Queue()
        self._steering: SteeringQueue | None = None
        self._abort: AbortSignal | None = None
        self._turn_in_progress = False
        self._shutting_down = False
        self._task: asyncio.Task[None] | None = None
        self._last_reply_to: str | None = last_reply_to
        self._last_sender: str | None = last_sender
        self._last_rfc_message_id: str = ""
        self._status_client = StatusClient()
        self._subject = subject
        self._last_activity = time.monotonic()
        self._steered_records: list[tuple[str, InboundMessage]] = []
        self._pending_abort_messages: list[InboundMessage] = []
        self._steer_download_tasks: set[asyncio.Task[None]] = set()
        self._pending_steer_msgs: dict[str, InboundMessage] = {}
        self._pre_downloaded: dict[str, tuple[list[Path], list[str]]] = {}
        self._rate_limit_notice_sent = False

    async def _download_and_push_steer(
        self,
        msg: InboundMessage,
        steering: SteeringQueue,
    ) -> None:
        rt = self.runtime
        try:
            saved_files: list[Path] = []
            skipped: list[str] = []
            if msg.attachments and rt is not None:
                saved_files, skipped = await self._download_attachments_raw(rt, msg)
                self._pre_downloaded[msg.message_id] = (saved_files, skipped)
            if not self._turn_in_progress or self._steering is not steering:
                self._inbox.put_nowait(msg)
                return
            steered_text = format_inbound_prompt(
                msg,
                downloaded_files=saved_files or None,
                skipped_attachments=skipped or None,
            )
            self._steered_records.append((steered_text, msg))
            steering.put_nowait(steered_text)
        except asyncio.CancelledError:
            self._inbox.put_nowait(msg)
            raise
        except Exception:
            logger.warning("Failed preparing steered message %s; queueing for next turn", msg.message_id, exc_info=True)
            self._inbox.put_nowait(msg)
        finally:
            self._pending_steer_msgs.pop(msg.message_id, None)

    def _enqueue_mid_turn(self, msg: InboundMessage) -> bool:
        if self.guard.classify_mid_turn(msg.text) is ControlIntent.ABORT and self._abort is not None:
            self._pending_abort_messages.append(msg)
            self._abort.trigger("user cancelled via channel")
            return True
        steering = self._steering
        if steering is None:
            return False
        if msg.attachments and self.runtime is not None:
            self._pending_steer_msgs[msg.message_id] = msg
            task = asyncio.create_task(
                self._download_and_push_steer(msg, steering),
                name=f"channel-steer-dl-{self.thread_id}-{msg.message_id}",
            )
            self._steer_download_tasks.add(task)
            task.add_done_callback(self._steer_download_tasks.discard)
            return True
        steered_text = format_inbound_prompt(msg)
        self._steered_records.append((steered_text, msg))
        steering.put_nowait(steered_text)
        return True

    async def enqueue(self, msg: InboundMessage) -> None:
        """Accept an inbound message, steering/aborting mid-turn or queueing for the worker."""
        self._last_reply_to = msg.message_id
        self._last_sender = msg.sender
        if msg.subject.strip():
            self._subject = msg.subject.strip()
        self._last_activity = time.monotonic()

        if self._turn_in_progress and self._enqueue_mid_turn(msg):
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
        checked_busy = False
        if self.runtime is not None and remaining <= 0:
            if self._can_evict():
                return False, None
            checked_busy = True
            wait_timeout = min(10.0, max(0.05, self.config.idle_timeout_s))
        else:
            wait_timeout = remaining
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

        if checked_busy:
            return True, None
        idle_elapsed = (time.monotonic() - self._last_activity) >= self.config.idle_timeout_s
        return (not (idle_elapsed and self._can_evict())), None

    async def _run_loop(self) -> None:
        while not self._shutting_down:
            if not self._inbox.empty():
                msg = self._inbox.get_nowait()
                await self._handle_inbound_message(msg)
                self._last_activity = time.monotonic()
                if self._shutting_down:
                    return
                continue
            if self.runtime is not None and self.runtime.kernel.has_pending_events():
                await self._handle_kernel_events()
                self._last_activity = time.monotonic()
                if self._shutting_down:
                    return
                continue
            should_continue, next_msg = await self._wait_for_work()
            if self._shutting_down:
                return
            if next_msg is not None:
                await self._handle_inbound_message(next_msg)
                self._last_activity = time.monotonic()
                if self._shutting_down:
                    return
                continue
            if not should_continue:
                await self._park_runtime()
                if self._shutting_down:
                    return
                if not self._inbox.empty():
                    continue
                if self._on_parked is not None:
                    self._on_parked(self.thread_id)
                return

    async def _load_runtime_with_recovery(self, resume_id: str | None) -> tuple[AgentRuntime, bool]:
        if resume_id is None:
            return await asyncio.to_thread(self._runtime_factory, resume_id=None), False
        try:
            return await asyncio.to_thread(self._runtime_factory, resume_id=resume_id), False
        except (SessionNotFoundError, FileNotFoundError) as exc:
            logger.warning(
                "Session %s for thread %s missing (%s); creating a fresh session",
                resume_id,
                self.thread_id,
                exc,
            )
            return await asyncio.to_thread(self._runtime_factory, resume_id=None), True

    async def _acquire_lock_with_handoff(self, rt: AgentRuntime) -> Any:
        try:
            return await asyncio.to_thread(_acquire_session_lock, rt)
        except SessionLockedError:
            if self._release_session_owner is None:
                raise
            await self._release_session_owner(rt.active_session.id, self)
            return await asyncio.to_thread(_acquire_session_lock, rt)

    async def _ensure_runtime(self, subject: str) -> tuple[AgentRuntime, bool]:
        """Load or resume the thread's runtime. Return ``(runtime, is_first_turn)``."""
        if self.runtime is not None:
            return self.runtime, False

        existing = await asyncio.to_thread(self.store.get_thread, self.channel, self.thread_id)
        resume_id = existing.session_id if existing is not None else None
        if resume_id is not None and self._release_session_owner is not None:
            await self._release_session_owner(resume_id, self)
        rt, recovered = await self._load_runtime_with_recovery(resume_id)
        is_first_turn = existing is None
        if is_first_turn or recovered:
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
                last_message_id=self._last_reply_to,
                last_sender=self._last_sender,
                status="idle",
            )
        self._active_session_id = rt.active_session.id
        self._last_session_mtime_ns = await asyncio.to_thread(_session_file_mtime_ns, rt)
        self.runtime = rt
        return rt, is_first_turn

    async def _close_runtime_client(self, rt: AgentRuntime) -> None:
        aclose = getattr(rt.client, "aclose", None)
        if not callable(aclose):
            return
        with contextlib.suppress(Exception):
            result = aclose()
            if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
                await result

    async def _park_runtime(self) -> None:
        async with self._park_lock:
            rt = self.runtime
            self.runtime = None
            self._last_session_mtime_ns = None
            try:
                if rt is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(rt.persist)
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(rt.kernel.close)
                    await self._close_runtime_client(rt)
            finally:
                if self.runtime is None:
                    self._active_session_id = None
            if rt is not None:
                logger.info("Parked idle thread %s (session %s)", self.thread_id, rt.active_session.id)

    async def _download_one_attachment(
        self,
        msg: InboundMessage,
        att: InboundAttachment,
        dest_dir: Path,
    ) -> tuple[Path | None, str | None]:
        adapter_cfg = getattr(self.adapter, "_config", None)
        max_bytes = getattr(adapter_cfg, "max_inbound_attachment_bytes", None)
        if isinstance(max_bytes, int) and att.size is not None and att.size > max_bytes:
            limit_mb = max_bytes / (1024 * 1024)
            return None, f"{att.filename} (exceeds {limit_mb:.0f} MB limit)"
        try:
            saved = await self.adapter.download_attachment(msg, att, dest_dir)
        except Exception as exc:
            logger.warning("Failed downloading attachment %s", att.filename, exc_info=True)
            return None, f"{att.filename} (download failed: {exc})"
        if saved is None:
            return None, f"{att.filename} (skipped or exceeds size limit)"
        return saved, None

    async def _download_attachments_raw(self, rt: AgentRuntime, msg: InboundMessage) -> tuple[list[Path], list[str]]:
        if not msg.attachments:
            return [], []
        dest_dir = await asyncio.to_thread(_ensure_inbound_dir, rt.scratch_dir, self.config.cwd)
        results = await asyncio.gather(*(self._download_one_attachment(msg, att, dest_dir) for att in msg.attachments))
        saved_paths: list[Path] = []
        skipped: list[str] = []
        for saved, reason in results:
            if saved is not None:
                saved_paths.append(saved)
            elif reason is not None:
                skipped.append(reason)
        return saved_paths, skipped

    async def _download_attachments(
        self,
        rt: AgentRuntime,
        msg: InboundMessage,
    ) -> tuple[list[MediaAttachment], list[Path], list[str]]:
        pre = self._pre_downloaded.pop(msg.message_id, None)
        if pre is not None:
            saved_paths, skipped = pre
        else:
            saved_paths, skipped = await self._download_attachments_raw(rt, msg)
        if not saved_paths:
            return [], [], skipped
        allowed_mods = _get_allowed_modalities(rt)
        media_atts: list[MediaAttachment] = []
        file_paths: list[Path] = []
        for saved in saved_paths:
            media = await asyncio.to_thread(_load_media_if_supported, saved, allowed_modalities=allowed_mods)
            if media is not None:
                media_atts.append(media)
            else:
                file_paths.append(saved)
        return media_atts, file_paths, skipped

    async def _set_message_keywords(
        self,
        message_id: str | None,
        keywords: dict[str, bool | None],
    ) -> None:
        if not message_id:
            return
        fn = getattr(self.adapter, "set_keywords", None)
        if not callable(fn):
            return
        with contextlib.suppress(Exception):
            result = fn(message_id, keywords)
            if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
                await result

    async def _check_pre_turn_rate_limit(
        self,
        *,
        in_reply_to: str | None,
        recipient: str | None,
        subject: str,
    ) -> bool:
        """Return True if outbound replies are currently rate-limited (sending one notice if needed)."""
        recent = await asyncio.to_thread(
            self.store.count_recent_outbound,
            self.channel,
            self.thread_id,
            window_s=self.guard.rate_limit_window_s,
        )
        decision = self.guard.check_outbound_rate(recent)
        if decision.allowed:
            self._rate_limit_notice_sent = False
            return False
        logger.warning("Skipping turn for rate-limited thread %s: %s", self.thread_id, decision.reason)
        await self._send_rate_limit_notice_once(
            in_reply_to=in_reply_to,
            recipient=recipient,
            subject=subject,
        )
        return True

    async def _send_rate_limit_notice_once(
        self,
        *,
        in_reply_to: str | None,
        recipient: str | None,
        subject: str,
    ) -> None:
        if self._rate_limit_notice_sent:
            return
        self._rate_limit_notice_sent = True
        limit = self.guard.max_replies_per_window
        win = format_rate_limit_window(self.guard.rate_limit_window_s)
        notice_text = (
            f"Reply circuit breaker tripped ({limit} replies in {win}) — pausing replies on this thread "
            "until the window resets. Pass --max-replies / --rate-limit-window-seconds to adjust."
        )
        reply = OutboundReply(
            thread_id=self.thread_id,
            in_reply_to=in_reply_to,
            text=notice_text,
            html=render_markdown_html(notice_text),
            subject=subject or None,
            recipient=recipient,
        )
        with contextlib.suppress(Exception):
            await self.adapter.send_reply(reply)

    async def _sync_session_if_modified_on_disk(self, rt: AgentRuntime) -> None:
        current_mtime = await asyncio.to_thread(_session_file_mtime_ns, rt)
        if (
            current_mtime is not None
            and self._last_session_mtime_ns is not None
            and current_mtime != self._last_session_mtime_ns
        ):
            reloaded = await asyncio.to_thread(_reload_session_messages_from_disk, rt)
            if reloaded:
                logger.info("Reloaded externally modified session %s from disk", rt.active_session.id)
        if current_mtime is not None:
            self._last_session_mtime_ns = current_mtime

    async def _safe_send_error(
        self,
        *,
        in_reply_to: str | None,
        recipient: str | None,
        subject: str,
        text: str,
    ) -> None:
        try:
            await self._send_rate_limited(
                in_reply_to=in_reply_to,
                recipient=recipient,
                subject=subject,
                text=text,
            )
        except Exception:
            logger.warning("Failed sending error reply for thread %s", self.thread_id, exc_info=True)

    async def _mark_inbound_processed(self, msg: InboundMessage) -> None:
        await asyncio.to_thread(self.store.update_inbound_status, self.channel, msg.message_id, "processed")
        with contextlib.suppress(Exception):
            await self.adapter.mark_processed(msg)

    async def _handle_inbound_message(self, msg: InboundMessage) -> None:
        self._handling_message = True
        turn_lock: Any = None
        working_marked = False
        try:
            if await self._check_pre_turn_rate_limit(
                in_reply_to=msg.message_id,
                recipient=msg.sender,
                subject=msg.subject or self._subject,
            ):
                await asyncio.to_thread(self.store.update_inbound_status, self.channel, msg.message_id, "rate_limited")
                return

            await self._set_message_keywords(msg.message_id, {"$seen": True, "$quartz_working": True})
            working_marked = True

            rt, is_first_turn = await self._ensure_runtime(msg.subject)
            try:
                turn_lock = await self._acquire_lock_with_handoff(rt)
            except SessionLockedError:
                await self._park_runtime()
                raise

            if not is_first_turn:
                await self._sync_session_if_modified_on_disk(rt)

            media_atts, extra_files, skipped_atts = await self._download_attachments(rt, msg)
            prompt_text = format_inbound_prompt(
                msg,
                downloaded_files=extra_files or None,
                skipped_attachments=skipped_atts or None,
                is_first_turn=is_first_turn,
            )
            rt.messages.append({"role": "user", "content": build_user_content(prompt_text, media_atts)})
            rfc_msg_id = str((msg.headers or {}).get("message-id") or "").strip()
            if rfc_msg_id:
                self._last_rfc_message_id = rfc_msg_id
            status = await self._execute_turn(
                rt,
                in_reply_to=msg.message_id,
                recipient=msg.sender,
                subject=msg.subject or self._subject,
                rfc_message_id=rfc_msg_id or self._last_rfc_message_id,
            )
            self._last_session_mtime_ns = await asyncio.to_thread(_session_file_mtime_ns, rt)
            if status in (TurnStatus.OK, TurnStatus.ABORTED):
                await self._mark_inbound_processed(msg)
            else:
                await asyncio.to_thread(self.store.update_inbound_status, self.channel, msg.message_id, "error")
        except _SessionBusyInThreadError:
            logger.warning(
                "Session busy in another email thread for %s while handling %s", self.thread_id, msg.message_id
            )
            await asyncio.to_thread(self.store.update_inbound_status, self.channel, msg.message_id, "locked")
            await self._safe_send_error(
                in_reply_to=msg.message_id,
                recipient=msg.sender,
                subject=msg.subject or self._subject,
                text=(
                    "This thread's Quartz session is currently busy handling another email thread. "
                    "Wait for that reply to finish and reply here to retry (this message has not been applied yet)."
                ),
            )
        except SessionLockedError:
            logger.warning("Session locked for thread %s while handling %s", self.thread_id, msg.message_id)
            await asyncio.to_thread(self.store.update_inbound_status, self.channel, msg.message_id, "locked")
            await self._safe_send_error(
                in_reply_to=msg.message_id,
                recipient=msg.sender,
                subject=msg.subject or self._subject,
                text=(
                    "This thread's Quartz session is currently active in a terminal. "
                    "Close it there and reply to retry (this message has not been applied yet)."
                ),
            )
        except Exception as exc:
            logger.exception("Unhandled error handling inbound message %s", msg.message_id)
            await asyncio.to_thread(self.store.update_inbound_status, self.channel, msg.message_id, "error")
            await self._safe_send_error(
                in_reply_to=msg.message_id,
                recipient=msg.sender,
                subject=msg.subject or self._subject,
                text=(
                    f"Quartz hit an error while handling this thread: {exc}\n\n"
                    "This message was not completed; reply here to retry."
                ),
            )
        finally:
            if turn_lock is not None:
                await asyncio.to_thread(_release_session_lock, turn_lock)
            if working_marked:
                await self._set_message_keywords(msg.message_id, {"$quartz_working": None})
            self._handling_message = False

    async def _handle_kernel_events(self) -> None:
        rt = self.runtime
        if rt is None:
            return
        self._handling_message = True
        turn_lock: Any = None
        try:
            turn_lock = await self._acquire_lock_with_handoff(rt)
            await self._sync_session_if_modified_on_disk(rt)
            notice = drain_runtime_bash_events(rt)
            if not notice:
                return
            await self._execute_turn(
                rt,
                in_reply_to=self._last_reply_to,
                recipient=self._last_sender,
                subject=self._subject,
            )
            self._last_session_mtime_ns = await asyncio.to_thread(_session_file_mtime_ns, rt)
        except Exception:
            logger.exception("Error handling kernel events for thread %s", self.thread_id)
        finally:
            if turn_lock is not None:
                await asyncio.to_thread(_release_session_lock, turn_lock)
            self._handling_message = False

    async def _finalize_mid_turn_messages(
        self,
        unconsumed_texts: list[str],
        *,
        records: list[tuple[str, InboundMessage]],
        aborts: list[InboundMessage],
    ) -> None:
        remaining_unconsumed: dict[str, int] = {}
        for text in unconsumed_texts:
            remaining_unconsumed[text] = remaining_unconsumed.get(text, 0) + 1

        requeue: list[InboundMessage] = []
        consumed: list[InboundMessage] = []
        for text, msg in reversed(records):
            count = remaining_unconsumed.get(text, 0)
            if count > 0:
                remaining_unconsumed[text] = count - 1
                requeue.append(msg)
            else:
                consumed.append(msg)

        for msg in reversed(requeue):
            self._inbox.put_nowait(msg)
        for msg in consumed:
            await self._mark_inbound_processed(msg)
        for msg in aborts:
            await self._mark_inbound_processed(msg)

    async def _delayed_ack_worker(
        self,
        *,
        session_id: str,
        in_reply_to: str | None,
        recipient: str | None,
        subject: str,
        ack_after_seconds: float,
    ) -> None:
        await asyncio.sleep(ack_after_seconds)
        if not self._turn_in_progress or self._shutting_down:
            return
        ack_text = f"Still working on this (session {session_id}) — reply /stop to cancel."
        reply = OutboundReply(
            thread_id=self.thread_id,
            in_reply_to=in_reply_to,
            text=ack_text,
            html=render_markdown_html(ack_text),
            subject=subject or None,
            recipient=recipient,
        )
        try:
            await self.adapter.send_reply(reply)
        except Exception:
            logger.warning("Delayed ack email failed on thread %s", self.thread_id, exc_info=True)

    async def _interim_segment_worker(
        self,
        *,
        view: ChannelTurnView,
        sent_segments: list[str],
        stop_event: asyncio.Event,
        in_reply_to: str | None,
        recipient: str | None,
        subject: str,
        quiet_seconds: float,
        min_interval_seconds: float,
    ) -> None:
        """Email completed streamed-text segments mid-turn on the same thread.

        A segment is complete when no new text has streamed for
        ``quiet_seconds``. Sent segments are recorded so the final reply can
        have them stripped (no duplicates). Direct adapter sends (like the
        delayed ack) so interim updates never consume the final-reply quota.
        """
        poll_s = 0.05 if quiet_seconds <= 0 else min(0.5, max(0.01, quiet_seconds / 2))
        flushed_generation = view.text_generation
        flushed_len = 0
        last_send_at = 0.0
        while self._turn_in_progress and not self._shutting_down and not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=poll_s)
                break
            except TimeoutError:
                pass
            generation = view.text_generation
            if generation != flushed_generation:
                flushed_generation = generation
                flushed_len = 0
            if view.pending_length <= flushed_len:
                continue
            if view.last_text_at <= 0 or time.monotonic() - view.last_text_at < quiet_seconds:
                continue
            now = time.monotonic()
            if last_send_at and now - last_send_at < min_interval_seconds:
                continue
            pending_snapshot = view.pending_text
            segment_exact = pending_snapshot[flushed_len:]
            segment = segment_exact.strip()
            if not segment:
                flushed_len = len(pending_snapshot)
                continue
            reply = OutboundReply(
                thread_id=self.thread_id,
                in_reply_to=in_reply_to,
                text=segment,
                html=render_markdown_html(segment),
                subject=subject or None,
                recipient=recipient,
            )
            try:
                await self.adapter.send_reply(reply)
            except Exception:
                logger.warning("Interim segment email failed on thread %s", self.thread_id, exc_info=True)
                last_send_at = now
                continue
            sent_segments.append(segment)
            flushed_len = len(pending_snapshot)
            last_send_at = now

    async def _cancel_steer_downloads(self) -> None:
        tasks = list(self._steer_download_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _execute_turn(
        self,
        rt: AgentRuntime,
        *,
        in_reply_to: str | None,
        recipient: str | None,
        subject: str,
        rfc_message_id: str = "",
    ) -> TurnStatus:
        rfc_id = (rfc_message_id or self._last_rfc_message_id).strip()
        progress: ProgressTracker | None = None
        if rfc_id and self._status_client.available():
            self_addr = str(getattr(self.adapter, "self_address", "") or "")
            agent_name = format_agent_display_name(self_addr)
            progress = ProgressTracker(
                self._status_client,
                rfc_message_id=rfc_id,
                agent_name=agent_name,
                agent_email=self_addr,
            )
            progress.start()
        view = ChannelTurnView(progress=progress)
        abort = AbortSignal()
        steering = SteeringQueue()
        self._abort = abort
        self._steering = steering
        self._turn_in_progress = True
        turn_started = time.monotonic()
        ack_task: asyncio.Task[None] | None = None
        ack_after_seconds = self.config.effective_ack_after_seconds()
        if ack_after_seconds > 0 and (in_reply_to or recipient):
            ack_task = asyncio.create_task(
                self._delayed_ack_worker(
                    session_id=rt.active_session.id,
                    in_reply_to=in_reply_to,
                    recipient=recipient,
                    subject=subject,
                    ack_after_seconds=ack_after_seconds,
                ),
                name=f"channel-ack-{self.thread_id}",
            )
        sent_interims: list[str] = []
        interim_stop = asyncio.Event()
        interim_task: asyncio.Task[None] | None = None
        interim_quiet_s = self.config.interim_segment_quiet_seconds
        if interim_quiet_s is not None and interim_quiet_s >= 0 and (in_reply_to or recipient):
            interim_task = asyncio.create_task(
                self._interim_segment_worker(
                    view=view,
                    sent_segments=sent_interims,
                    stop_event=interim_stop,
                    in_reply_to=in_reply_to,
                    recipient=recipient,
                    subject=subject,
                    quiet_seconds=float(interim_quiet_s),
                    min_interval_seconds=float(self.config.interim_min_interval_seconds),
                ),
                name=f"channel-interim-{self.thread_id}",
            )
        await asyncio.to_thread(
            self.store.set_thread_status,
            self.channel,
            self.thread_id,
            "working",
            last_message_id=in_reply_to,
            last_sender=self._last_sender,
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
            if ack_task is not None and not ack_task.done():
                ack_task.cancel()
            if ack_task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await ack_task
            interim_stop.set()
            if interim_task is not None:
                try:
                    await asyncio.wait_for(interim_task, timeout=15.0)
                except TimeoutError, asyncio.CancelledError, Exception:
                    if not interim_task.done():
                        interim_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await interim_task
            await self._cancel_steer_downloads()
            self._abort = None
            self._steering = None
            records = list(self._steered_records)
            aborts = list(self._pending_abort_messages)
            self._steered_records.clear()
            self._pending_abort_messages.clear()
            unconsumed: list[str] = []
            while not steering.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    unconsumed.append(steering.get_nowait())
            await self._finalize_mid_turn_messages(unconsumed, records=records, aborts=aborts)
            await asyncio.to_thread(
                self.store.set_thread_status,
                self.channel,
                self.thread_id,
                "idle",
                last_sender=self._last_sender,
            )

        elapsed_s = time.monotonic() - turn_started
        pending_approval_req_id = ""
        if progress is not None:
            pending_approval_req_id = progress.pending_approval_req_id
            await progress.close()
        await self._deliver_outcome(
            outcome.status,
            outcome.error,
            view,
            in_reply_to=in_reply_to,
            recipient=recipient,
            subject=subject,
            abort_reason=abort.reason,
            session_id=rt.active_session.id,
            acp_session_id=getattr(rt.active_session, "acp_session_id", None),
            elapsed_s=elapsed_s,
            sent_interims=tuple(sent_interims),
        )
        if rfc_id and self._status_client.available():
            if outcome.status is TurnStatus.OK and pending_approval_req_id:

                async def _resume_after_sudo(req_id: str, res: dict[str, Any]) -> None:
                    if self._shutting_down:
                        return
                    prompt = format_sudo_resolution_prompt(req_id, res)
                    synthetic = InboundMessage(
                        channel=self.channel,
                        thread_id=self.thread_id,
                        message_id=in_reply_to or "",
                        sender=recipient or self._last_sender or "",
                        sender_name=None,
                        subject=subject or self._subject,
                        text=prompt,
                        raw_text=prompt,
                        timestamp="",
                        headers={"message-id": rfc_id},
                    )
                    await self.enqueue(synthetic)

                spawn_post_turn_approval_watcher(
                    self._status_client,
                    rfc_message_id=rfc_id,
                    req_id=pending_approval_req_id,
                    on_resolved=_resume_after_sudo,
                )
            else:
                next_kw = (
                    "qz-done"
                    if outcome.status is TurnStatus.OK
                    else ("qz-error" if outcome.status is TurnStatus.ERROR else "")
                )
                try:
                    await self._status_client.delete_progress(rfc_id)
                except Exception:
                    logger.warning("channels: delete_progress failed for %s", rfc_id, exc_info=True)
                try:
                    await self._status_client.set_status(rfc_id, next_kw)
                except Exception:
                    logger.warning("channels: set_status %s failed for %s", next_kw, rfc_id, exc_info=True)
        return outcome.status

    async def _deliver_outcome(
        self,
        status: TurnStatus,
        error: BaseException | None,
        view: ChannelTurnView,
        *,
        in_reply_to: str | None,
        recipient: str | None,
        subject: str,
        abort_reason: str | None = None,
        session_id: str | None = None,
        acp_session_id: str | None = None,
        elapsed_s: float = 0.0,
        sent_interims: tuple[str, ...] = (),
    ) -> None:
        try:
            if status is TurnStatus.OK:
                final_text = view.final_text
                attachments = view.attachments
                if sent_interims:
                    final_text = _strip_sent_segments(final_text, sent_interims)
                    if not final_text and not attachments:
                        return
                if is_no_reply(final_text) and not attachments:
                    return
                reply_text = "" if is_no_reply(final_text) else final_text
                footer = _format_turn_footer(session_id, elapsed_s, acp_session_id=acp_session_id)
                await self._send_rate_limited(
                    in_reply_to=in_reply_to,
                    recipient=recipient,
                    subject=subject,
                    text=reply_text,
                    html=render_markdown_html(reply_text, footer=footer) if reply_text else None,
                    attachments=attachments,
                )
                return

            if status is TurnStatus.ABORTED:
                if abort_reason == "gateway shutting down":
                    abort_text = (
                        "Quartz channel gateway restarted or shut down while handling this turn. Reply here to retry."
                    )
                else:
                    abort_text = "Stopped the current turn as requested."
                await self._send_rate_limited(
                    in_reply_to=in_reply_to,
                    recipient=recipient,
                    subject=subject,
                    text=abort_text,
                )
                return

            if status is TurnStatus.ERROR:
                await self._send_rate_limited(
                    in_reply_to=in_reply_to,
                    recipient=recipient,
                    subject=subject,
                    text=(
                        f"Quartz hit an error while handling this thread: {error}\n\n"
                        "This message was not completed; reply here to retry."
                    ),
                )
        except Exception:
            logger.exception("Failed delivering turn outcome for thread %s", self.thread_id)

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
            window_s=self.guard.rate_limit_window_s,
        )
        decision = self.guard.check_outbound_rate(recent)
        if not decision.allowed:
            logger.warning("Skipping outbound reply for thread %s: %s", self.thread_id, decision.reason)
            await self._send_rate_limit_notice_once(
                in_reply_to=in_reply_to,
                recipient=recipient,
                subject=subject,
            )
            return
        self._rate_limit_notice_sent = False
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
        logger.info(
            "Sent reply on thread %s (attachments=%d, provider_id=%s)",
            self.thread_id,
            len(attachments),
            provider_id or "-",
        )
        await asyncio.to_thread(
            self.store.record_outbound,
            self.channel,
            self.thread_id,
            in_reply_to,
            provider_id,
        )

    async def shutdown(self, *, grace_timeout_s: float = 5.0) -> None:
        """Stop the worker loop and persist/close any active runtime cleanly."""
        self._shutting_down = True
        if self._abort is not None and not self._abort.is_set():
            self._abort.trigger("gateway shutting down")
        task = self._task
        self._task = None
        if task is not None and not task.done():
            if self._turn_in_progress:
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=grace_timeout_s)
                except TimeoutError:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                except asyncio.CancelledError:
                    task.cancel()
                    raise
            else:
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
        detached_jobs_fn: Callable[[], list[tuple[Path, dict[str, Any]]]] | None = None,
    ) -> None:
        self.adapter = adapter
        self.store = store
        self.guard = guard
        self.config = config
        self._runtime_factory = runtime_factory or _default_runtime_factory(config)
        self._loop_fn = loop_fn
        self._detached_jobs_fn = detached_jobs_fn or DetachedJobRegistry(lambda _: (None, {})).running_detached
        self._actors: dict[str, ThreadActor] = {}
        self._stop_event = asyncio.Event()

    def _init_key(self) -> str:
        addr = extract_email_address(self.adapter.self_address)
        if addr:
            return f"{self.adapter.name}:{addr}"
        return self.adapter.name

    async def _release_session_owner(self, session_id: str, requester: ThreadActor) -> None:
        """Park another idle thread actor holding *session_id* so *requester* can resume it."""
        for other in list(self._actors.values()):
            if other is requester or other._active_session_id != session_id:
                continue
            if other._turn_in_progress or other._handling_message:
                deadline = time.monotonic() + 0.5
                while (other._turn_in_progress or other._handling_message) and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                if other._turn_in_progress or other._handling_message:
                    raise _SessionBusyInThreadError(session_id, other.thread_id)
            if other._active_session_id == session_id:
                await other._park_runtime()

    def _on_actor_parked(self, thread_id: str, actor: ThreadActor) -> None:
        if self._actors.get(thread_id) is actor and actor._inbox.empty():
            self._actors.pop(thread_id, None)
        if not self._actors:
            import gc

            from quartz.kernel.zygote import close_shared_zygotes

            with contextlib.suppress(Exception):
                close_shared_zygotes()
            gc.collect()

    def _get_or_create_actor(
        self,
        thread_id: str,
        *,
        last_reply_to: str | None = None,
        last_sender: str | None = None,
        subject: str = "",
    ) -> ThreadActor:
        actor = self._actors.get(thread_id)
        if actor is None:
            created: ThreadActor | None = None

            def _on_parked(tid: str) -> None:
                if created is not None:
                    self._on_actor_parked(tid, created)

            created = ThreadActor(
                channel=self.adapter.name,
                thread_id=thread_id,
                adapter=self.adapter,
                store=self.store,
                guard=self.guard,
                config=self.config,
                runtime_factory=self._runtime_factory,
                loop_fn=self._loop_fn,
                last_reply_to=last_reply_to,
                last_sender=last_sender,
                subject=subject,
                on_parked=_on_parked,
                release_session_owner=self._release_session_owner,
            )
            self._actors[thread_id] = created
            return created
        return actor

    async def handle_message(self, msg: InboundMessage) -> None:
        """Validate, deduplicate, and dispatch a single inbound message."""
        if not msg.message_id.strip() or not msg.thread_id.strip():
            logger.warning(
                "Dropping inbound message with empty id (message_id=%r, thread_id=%r)",
                msg.message_id,
                msg.thread_id,
            )
            return
        channel = self.adapter.name
        decision = self.guard.check_inbound(msg)
        if not decision.allowed:
            if decision.action.value != "ignore_self":
                claimed = await asyncio.to_thread(
                    self.store.claim_inbound,
                    channel,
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
            channel,
            msg.message_id,
            msg.thread_id,
            msg.sender,
            status="queued",
        )
        if not claimed:
            return
        logger.info(
            "Received %s message %s on thread %s from %s",
            channel,
            msg.message_id,
            msg.thread_id,
            msg.sender,
        )
        actor = self._get_or_create_actor(msg.thread_id)
        await actor.enqueue(msg)

    async def _seed_history_message(self, msg: InboundMessage) -> None:
        if not msg.message_id.strip() or not msg.thread_id.strip():
            return
        await asyncio.to_thread(
            self.store.claim_inbound,
            self.adapter.name,
            msg.message_id,
            msg.thread_id,
            msg.sender,
            status="skipped_history",
        )

    async def _rehydrate_detached_threads(self) -> None:
        try:
            jobs = await asyncio.to_thread(self._detached_jobs_fn)
        except Exception:
            logger.warning("Failed scanning detached jobs on startup", exc_info=True)
            return
        for _job_dir, meta in jobs:
            sid = meta.get("session_id")
            if not sid:
                continue
            rec = await asyncio.to_thread(self.store.get_thread_by_session_id, str(sid))
            if rec is None or rec.channel != self.adapter.name or rec.thread_id in self._actors:
                continue
            actor = self._get_or_create_actor(
                rec.thread_id,
                last_reply_to=rec.last_message_id,
                last_sender=rec.last_sender,
                subject=rec.subject,
            )
            try:
                await actor._ensure_runtime(rec.subject)
                actor._ensure_worker()
            except Exception:
                logger.warning("Failed rehydrating thread %s for detached job %s", rec.thread_id, sid, exc_info=True)
                self._actors.pop(rec.thread_id, None)

    async def _retry_catchup(self, handler: MessageHandler) -> bool:
        backoffs = (0.2, 0.5)
        for attempt in range(3):
            try:
                await self.adapter.catch_up(handler)
                return True
            except Exception:
                if attempt < len(backoffs):
                    logger.warning(
                        "Initial catch-up attempt %d failed for channel %s; retrying",
                        attempt + 1,
                        self.adapter.name,
                        exc_info=True,
                    )
                    await asyncio.sleep(backoffs[attempt])
                else:
                    logger.exception("Initial catch-up failed after retries for channel %s", self.adapter.name)
        return False

    async def _initial_sync(self) -> None:
        init_key = self._init_key()
        if not await asyncio.to_thread(self.store.is_channel_initialized, init_key):
            if not self.config.process_backlog:
                if await self._retry_catchup(self._seed_history_message):
                    await asyncio.to_thread(self.store.mark_channel_initialized, init_key)
            else:
                await asyncio.to_thread(self.store.mark_channel_initialized, init_key)
                await self._retry_catchup(self.handle_message)
            return
        await self._retry_catchup(self.handle_message)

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
        """Start recovery, WS stream listening, catch-up, and periodic reconciliation."""
        self._stop_event.clear()
        channel = self.adapter.name
        await asyncio.to_thread(self.store.reset_stale_working_threads, channel)
        await asyncio.to_thread(self.store.reset_queued_inbound, channel)
        set_unknown = getattr(self.adapter, "set_unknown_filter", None)
        if callable(set_unknown):
            set_unknown(lambda ids: self.store.filter_unknown_inbound(channel, ids))
        set_known = getattr(self.adapter, "set_known_check", None)
        if callable(set_known):
            set_known(lambda mid: self.store.is_inbound_known(channel, mid))
        await self._rehydrate_detached_threads()

        start_task: asyncio.Task[None] | None = None
        catchup_task: asyncio.Task[None] | None = None
        stop_task: asyncio.Task[bool] | None = None
        try:
            needs_baseline_seed = not self.config.process_backlog and not await asyncio.to_thread(
                self.store.is_channel_initialized, self._init_key()
            )
            if needs_baseline_seed:
                await self._initial_sync()
                start_task = asyncio.create_task(self.adapter.start(self.handle_message), name="channel-adapter-start")
            else:
                start_task = asyncio.create_task(self.adapter.start(self.handle_message), name="channel-adapter-start")
                await asyncio.sleep(0)
                await self._initial_sync()
            catchup_task = asyncio.create_task(self._catchup_loop(), name="channel-catchup-loop")
            stop_task = asyncio.create_task(self._stop_event.wait(), name="channel-stop-wait")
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
        except BaseException:
            for task in (start_task, catchup_task, stop_task):
                if task is not None and not task.done():
                    task.cancel()
            for task in (start_task, catchup_task, stop_task):
                if task is not None:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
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
