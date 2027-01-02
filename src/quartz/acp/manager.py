"""Host-side manager for one ACP agent process and its sessions.

The manager is the policy and lifecycle owner sitting between a
Quartz loop and `AgyAcpClient`:

- one lazily spawned agent process per manager, idle-evicted after
  `idle_process_timeout_s` (the next prompt respawns and resumes);
- one pinned ACP session per caller key (model / thought / mode are
  applied at creation and re-applied after resume when the agent
  reports different current values);
- per-session prompt locks (one turn per session at a time, allowing
  unrelated sessions to run concurrently) that race abort;
- non-interactive permission decisions by tool kind x session mode;
- bounded turn results (transcript caps) so a verbose agent turn
  cannot blow the calling model's context.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import shutil
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from pathlib import Path
from typing import Any

from quartz.acp.client import AcpClientError, AgyAcpClient, SessionResult
from quartz.acp.config import load_acp_config
from quartz.acp.types import (
    AcpConfig,
    AgyResult,
    DoctorReport,
    PermissionDecision,
    PermissionOption,
    PermissionRequest,
    SessionSettings,
    ToolCallSummary,
)

logger = logging.getLogger(__name__)

_MAX_SESSIONS = 32
_TEXT_CAP_CHARS = 24_000
_SUMMARY_CAP_CHARS = 300
_THOUGHT_PREFERENCE = ("xhigh", "high", "medium", "low")
_EDIT_MODES = ("accept-edits", "auto")
_EDIT_KINDS = ("edit", "delete", "move")
_AUTO_ONLY_KINDS = ("execute", "other")


def _find_option(options: Sequence[dict[str, Any]], option_id: str) -> dict[str, Any] | None:
    for item in options:
        if item.get("id") == option_id:
            return item
    return None


def _option_values(option: dict[str, Any] | None) -> tuple[str, ...]:
    if not option:
        return ()
    return tuple(
        str(o["value"]) for o in (option.get("options") or []) if isinstance(o, dict) and o.get("value") is not None
    )


def _current_value(option: dict[str, Any] | None) -> str | None:
    value = option.get("currentValue") if option else None
    return str(value) if value is not None else None


def _pick_allow_option(options: Sequence[PermissionOption]) -> str | None:
    for opt in options:
        if opt.kind == "allow_once":
            return opt.option_id
    for preferred in ("allow_once", "allow"):
        for opt in options:
            if opt.option_id == preferred and opt.kind != "allow_always":
                return opt.option_id
    for opt in options:
        if "allow" in opt.option_id and "always" not in opt.option_id and opt.kind != "allow_always":
            return opt.option_id
    return None


def _bounded_json_preview(value: Any, limit: int = _SUMMARY_CAP_CHARS) -> str:
    """Incrementally encode *value* to JSON and stop once *limit* chars are produced."""
    parts: list[str] = []
    size = 0
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), default=str)
    for chunk in encoder.iterencode(value):
        parts.append(chunk)
        size += len(chunk)
        if size >= limit:
            break
    return "".join(parts)[:limit]


def _summary_text(update: dict[str, Any]) -> str:
    for key in ("rawOutput", "content", "rawInput", "args"):
        value = update.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            return value[:_SUMMARY_CAP_CHARS]
        return _bounded_json_preview(value, _SUMMARY_CAP_CHARS)
    return ""


@dataclasses.dataclass
class AcpSessionHandle:
    """Live binding between a caller key and one ACP session."""

    key: str
    session_id: str
    cwd: str
    model: str | None = None
    thought_level: str | None = None
    mode: str = "auto"
    last_used_s: float = 0.0
    warnings: tuple[str, ...] = ()
    config_options: tuple[dict[str, Any], ...] = ()
    available_models: tuple[str, ...] = ()
    available_modes: tuple[str, ...] = ()
    client_ref: Any = None

    def settings(self) -> SessionSettings:
        return SessionSettings(model=self.model, thought_level=self.thought_level, mode=self.mode)


class _TurnAccumulator:
    """Per-prompt update collector mirroring the reply-view clearing rule."""

    def __init__(self, extra_sink: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.extra_sink = extra_sink
        self.text_parts: list[str] = []
        self.post_tool_parts: list[str] = []
        self.tools: dict[str, dict[str, str]] = {}
        self.context_used: int | None = None
        self.context_size: int | None = None

    def feed(self, update: dict[str, Any]) -> None:
        kind = str(update.get("sessionUpdate") or "")
        if kind == "agent_message_chunk":
            content = update.get("content")
            text = content.get("text") if isinstance(content, dict) else None
            if isinstance(text, str) and text:
                self.text_parts.append(text)
                self.post_tool_parts.append(text)
        elif kind in ("tool_call", "tool_call_update"):
            if kind == "tool_call":
                self.post_tool_parts.clear()
            self._record_tool(update)
        elif kind == "usage_update":
            if isinstance(update.get("used"), int):
                self.context_used = int(update["used"])
            if isinstance(update.get("size"), int):
                self.context_size = int(update["size"])
        if self.extra_sink is not None:
            with contextlib.suppress(Exception):
                self.extra_sink(update)

    def _record_tool(self, update: dict[str, Any]) -> None:
        tool_id = str(update.get("toolCallId") or update.get("tool_call_id") or "")
        record = self.tools.setdefault(tool_id, {"title": "", "kind": "", "status": "", "summary": ""})
        for field, key in (("title", "title"), ("kind", "kind"), ("status", "status")):
            if isinstance(update.get(key), str) and update[key]:
                record[field] = str(update[key])
        summary = _summary_text(update)
        if summary:
            record["summary"] = summary


class AgyManager:
    """Owns one ACP agent process and the sessions drawn from it."""

    def __init__(
        self,
        cwd: Path | str,
        config: AcpConfig | None = None,
        *,
        command_argv: Sequence[str] | None = None,
    ) -> None:
        self._cwd = Path(cwd).expanduser().resolve()
        self._config = config if config is not None else load_acp_config()
        self._command_argv = tuple(command_argv) if command_argv is not None else None
        self._client: AgyAcpClient | None = None
        self._sessions: dict[str, AcpSessionHandle] = {}
        self._by_session_id: dict[str, AcpSessionHandle] = {}
        self._accumulators: dict[str, _TurnAccumulator] = {}
        self._spawn_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._session_lock_refs: dict[str, int] = {}
        self._active_ops = 0
        self._idle_handle: asyncio.TimerHandle | None = None
        self._idle_close_task: asyncio.Task[None] | None = None
        self._last_activity_s = time.monotonic()
        self._closed = False

    @property
    def config(self) -> AcpConfig:
        return self._config

    def argv(self) -> tuple[str, ...]:
        if self._command_argv is not None:
            return self._command_argv
        argv = [self._config.resolve_command(), "acp"]
        if self._config.agent:
            argv += ["--agent", self._config.agent]
        argv += list(self._config.args)
        return tuple(argv)

    # -- process lifecycle -------------------------------------------------

    async def _ensure_client(self) -> AgyAcpClient:
        if self._client is not None and self._client.is_alive:
            return self._client
        async with self._spawn_lock:
            if self._client is not None and self._client.is_alive:
                return self._client
            if self._closed:
                raise AcpClientError("ACP manager is closed")
            if self._client is not None:
                await self._close_client(clear_sessions=True)
            client = AgyAcpClient(
                self.argv(),
                cwd=str(self._cwd),
                on_update=self._on_session_update,
                permission_handler=self._decide_permission,
            )
            try:
                await client.start()
                await client.initialize(client_name="quartz", client_version=self._client_version())
            except FileNotFoundError as exc:
                await client.close()
                raise AcpClientError(
                    f"ACP agent binary not found ({self.argv()[0]!r}). "
                    "Install the agent CLI or fix `command` in acp.json."
                ) from exc
            except Exception as exc:
                tail = client.stderr_tail().strip()
                await client.close()
                hint = "run `agy acp --login` in a local terminal first" if "auth" in str(exc).lower() else tail[:300]
                raise AcpClientError(f"ACP agent failed to start: {exc} {hint}".strip()) from exc
            self._client = client
            self._touch()
            return client

    @staticmethod
    def _client_version() -> str:
        try:
            from quartz import get_version

            return str(get_version())
        except Exception:
            return "0"

    def _touch(self) -> None:
        self._last_activity_s = time.monotonic()

    def _cancel_idle_timer(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    def _schedule_idle_timer(self) -> None:
        self._cancel_idle_timer()
        idle_s = self._config.idle_process_timeout_s
        if self._closed or self._active_ops > 0 or self._client is None or idle_s <= 0:
            return
        self._idle_handle = asyncio.get_running_loop().call_later(idle_s, self._on_idle_timeout)

    def _on_idle_timeout(self) -> None:
        self._idle_handle = None
        if self._closed or self._active_ops > 0 or self._client is None:
            return
        task = asyncio.create_task(self._close_client(clear_sessions=True), name="acp-idle-evict")
        self._idle_close_task = task

        def _clear(done_task: asyncio.Task[None]) -> None:
            if self._idle_close_task is done_task:
                self._idle_close_task = None
            if not done_task.cancelled():
                with contextlib.suppress(Exception):
                    done_task.exception()

        task.add_done_callback(_clear)

    @contextlib.asynccontextmanager
    async def _client_lease(self) -> AsyncGenerator[None]:
        """Mark a manager operation active so idle eviction cannot race it."""
        self._active_ops += 1
        self._cancel_idle_timer()
        try:
            close_task = self._idle_close_task
            if close_task is not None and not close_task.done():
                await asyncio.shield(close_task)
            yield
        finally:
            self._active_ops -= 1
            self._touch()
            if self._active_ops == 0:
                self._schedule_idle_timer()

    async def _close_client(self, *, clear_sessions: bool) -> None:
        self._cancel_idle_timer()
        client, self._client = self._client, None
        if clear_sessions:
            self._sessions.clear()
            self._by_session_id.clear()
            self._accumulators.clear()
        if client is not None:
            await client.close()

    async def aclose(self) -> None:
        self._closed = True
        self._cancel_idle_timer()
        close_task = self._idle_close_task
        self._idle_close_task = None
        if close_task is not None and not close_task.done():
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await close_task
        await self._close_client(clear_sessions=True)

    # -- update routing / permissions ---------------------------------------

    def kill_sync(self) -> None:
        """Synchronously kill the agent process group (shutdown fallback)."""
        if self._client is not None:
            self._client.kill_sync()

    def _on_session_update(self, session_id: str, update: dict[str, Any]) -> None:
        handle = self._by_session_id.get(session_id)
        if handle is not None:
            update_kind = str(update.get("sessionUpdate") or "")
            if update_kind == "config_option_update":
                opts = tuple(o for o in (update.get("configOptions") or []) if isinstance(o, dict))
                if opts:
                    handle.config_options = opts
            elif update_kind == "current_mode_update" and isinstance(update.get("currentModeId"), str):
                handle.mode = str(update["currentModeId"])
        accumulator = self._accumulators.get(session_id)
        if accumulator is not None:
            accumulator.feed(update)

    def _decide_permission(self, request: PermissionRequest) -> PermissionDecision:
        handle = self._by_session_id.get(request.session_id)
        mode = handle.mode if handle is not None else self._config.mode
        reason = self._policy_denial_reason(request.kind, mode)
        if reason is not None:
            logger.warning(
                "ACP permission cancelled (reason=%s, kind=%r, mode=%r, tool=%r, session=%s)",
                reason,
                request.kind,
                mode,
                request.title,
                request.session_id,
            )
            return PermissionDecision.cancelled()
        option = _pick_allow_option(request.options)
        if not option:
            logger.warning(
                "ACP permission cancelled (reason=no_allow_option, kind=%r, mode=%r, tool=%r, session=%s)",
                request.kind,
                mode,
                request.title,
                request.session_id,
            )
            return PermissionDecision.cancelled()
        return PermissionDecision.selected(option)

    def _policy_denial_reason(self, kind: str, mode: str) -> str | None:
        if not self._config.permission_policy.allows_kind(kind):
            return "policy_disabled"
        if kind in _EDIT_KINDS and mode not in _EDIT_MODES:
            return "mode_disallowed"
        if kind in _AUTO_ONLY_KINDS and mode != "auto":
            return "mode_disallowed"
        return None

    def _policy_allows(self, kind: str, mode: str) -> bool:
        return self._policy_denial_reason(kind, mode) is None

    # -- sessions ------------------------------------------------------------

    async def _apply_settings(
        self, client: AgyAcpClient, result: SessionResult, target: SessionSettings
    ) -> tuple[SessionSettings, tuple[str, ...], tuple[dict[str, Any], ...]]:
        warnings: list[str] = []
        options = list(result.config_options)
        sid = result.session_id
        model_opt = _find_option(options, "model")
        current_model = _current_value(model_opt) or result.current_model_id
        desired_model = target.model or current_model
        inferred_thought: str | None = None
        if desired_model and current_model != desired_model:
            valid = _option_values(model_opt)
            if valid and desired_model not in valid:
                # Some ACP servers expose effort-suffixed IDs in legacy `models`
                # (e.g. `gemini-4-neon-medium`) while `config_options["model"]`
                # expects the base ID (`gemini-4-neon`) + `thought_level`.
                matched_base: str | None = None
                for suffix in ("-xhigh", "-high", "-medium", "-low"):
                    if desired_model.endswith(suffix):
                        candidate = desired_model[: -len(suffix)]
                        if candidate in valid:
                            matched_base = candidate
                            inferred_thought = suffix[1:]
                            break
                if matched_base is not None:
                    desired_model = matched_base
            if valid and desired_model not in valid:
                warnings.append(f"model {desired_model!r} unavailable; keeping {current_model!r}")
            elif desired_model != current_model:
                options = list(await client.set_config_option(sid, "model", desired_model))
                current_model = desired_model
        thought_opt = _find_option(options, "thought_level")
        current_thought = _current_value(thought_opt)
        desired_thought = target.thought_level or inferred_thought or current_thought
        chosen_thought = current_thought
        if desired_thought and current_thought != desired_thought:
            valid_t = _option_values(thought_opt)
            if desired_thought in valid_t:
                chosen_thought = desired_thought
            elif valid_t:
                chosen_thought = next(
                    (v for v in _THOUGHT_PREFERENCE if v in valid_t),
                    valid_t[0] if valid_t else current_thought,
                )
                warnings.append(
                    f"thought level {desired_thought!r} unavailable for this model; using {chosen_thought!r}"
                )
            if chosen_thought and chosen_thought != current_thought:
                options = list(await client.set_config_option(sid, "thought_level", chosen_thought))
        mode_opt = _find_option(options, "mode")
        current_mode = result.current_mode_id or _current_value(mode_opt) or target.mode or "auto"
        available_modes = result.modes or _option_values(mode_opt)
        desired_mode = target.mode or current_mode
        if available_modes and desired_mode not in available_modes:
            warnings.append(f"mode {desired_mode!r} unavailable; keeping {current_mode!r}")
            desired_mode = current_mode
        elif desired_mode != current_mode:
            await client.set_mode(sid, desired_mode)
            current_mode = desired_mode
        effective = SessionSettings(model=current_model, thought_level=chosen_thought, mode=current_mode)
        return effective, tuple(warnings), tuple(options)

    @staticmethod
    def _needs_settings_update(handle: AcpSessionHandle, target: SessionSettings) -> bool:
        return (
            (target.model is not None and target.model != handle.model)
            or (target.thought_level is not None and target.thought_level != handle.thought_level)
            or (target.mode is not None and target.mode != handle.mode)
        )

    def session_lock(self, session_key: str) -> asyncio.Lock:
        """Return the per-session prompt lock for *session_key*."""
        lock = self._session_locks.get(session_key)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_key] = lock
        return lock

    async def ensure_session(
        self,
        session_key: str,
        *,
        cwd: Path | str | None = None,
        settings: SessionSettings | None = None,
        resume_session_id: str | None = None,
    ) -> AcpSessionHandle:
        """Return the live handle for `session_key`, creating/resuming as needed."""
        async with self._client_lease(), self._state_lock:
            return await self._ensure_session_locked(
                session_key,
                cwd=cwd,
                settings=settings,
                resume_session_id=resume_session_id,
            )

    async def _ensure_session_locked(
        self,
        session_key: str,
        *,
        cwd: Path | str | None = None,
        settings: SessionSettings | None = None,
        resume_session_id: str | None = None,
    ) -> AcpSessionHandle:
        base = settings or SessionSettings()
        target = SessionSettings(
            model=base.model or self._config.model,
            thought_level=base.thought_level or self._config.thought_level,
            mode=base.mode or self._config.mode,
        )
        cwd_str = str(Path(cwd).expanduser().resolve()) if cwd is not None else str(self._cwd)
        client = await self._ensure_client()
        cached = self._sessions.get(session_key)
        if cached is not None and cached.cwd == cwd_str and client.is_alive and cached.client_ref is client:
            if self._needs_settings_update(cached, target):
                probe = SessionResult(
                    session_id=cached.session_id,
                    models=cached.available_models,
                    current_model_id=cached.model,
                    modes=cached.available_modes or (cached.mode,),
                    current_mode_id=cached.mode,
                    config_options=cached.config_options,
                )
                effective, warnings, opts = await self._apply_settings(client, probe, target)
                self._store_handle(cached, effective, warnings)
                cached.config_options = opts
                cached.client_ref = client
                if probe.modes:
                    cached.available_modes = probe.modes
            self._touch()
            cached.last_used_s = time.monotonic()
            return cached
        candidate_id = resume_session_id
        if cached is not None:
            if candidate_id is None:
                candidate_id = cached.session_id
            await self._drop_handle(cached, close_remote=False)
        result: SessionResult | None = None
        if candidate_id:
            with contextlib.suppress(AcpClientError):
                result = await client.resume_session(candidate_id, cwd_str)
        if result is None:
            result = await client.new_session(cwd_str)
        effective, warnings, opts = await self._apply_settings(client, result, target)
        handle = AcpSessionHandle(
            key=session_key,
            session_id=result.session_id,
            cwd=cwd_str,
            model=effective.model,
            thought_level=effective.thought_level,
            mode=effective.mode or "auto",
            last_used_s=time.monotonic(),
            warnings=warnings,
            config_options=opts,
            available_models=result.models,
            available_modes=result.modes or _option_values(_find_option(opts, "mode")),
            client_ref=client,
        )
        self._sessions[session_key] = handle
        self._by_session_id[handle.session_id] = handle
        await self._evict_over_capacity(keep=handle)
        self._touch()
        return handle

    def _cleanup_session_lock_if_idle(self, session_key: str, lock: asyncio.Lock) -> None:
        if session_key in self._sessions or lock.locked():
            return
        if self._session_lock_refs.get(session_key, 0) > 0:
            return
        if self._session_locks.get(session_key) is lock:
            self._session_locks.pop(session_key, None)

    def _store_handle(self, handle: AcpSessionHandle, effective: SessionSettings, warnings: tuple[str, ...]) -> None:
        handle.model = effective.model
        handle.thought_level = effective.thought_level
        handle.mode = effective.mode or handle.mode
        handle.warnings = warnings

    async def _drop_handle(self, handle: AcpSessionHandle, *, close_remote: bool) -> None:
        self._sessions.pop(handle.key, None)
        self._by_session_id.pop(handle.session_id, None)
        lock = self._session_locks.get(handle.key)
        if lock is not None:
            self._cleanup_session_lock_if_idle(handle.key, lock)
        if close_remote and self._client is not None and self._client.is_alive:
            await self._client.close_session(handle.session_id)

    async def _evict_over_capacity(self, *, keep: AcpSessionHandle) -> None:
        while len(self._sessions) > _MAX_SESSIONS:
            stale = min(
                (
                    h
                    for h in self._sessions.values()
                    if h is not keep
                    and h.session_id not in self._accumulators
                    and not (self._session_locks.get(h.key) and self._session_locks[h.key].locked())
                ),
                key=lambda h: h.last_used_s,
                default=None,
            )
            if stale is None:
                return
            await self._drop_handle(stale, close_remote=True)

    # -- prompts -------------------------------------------------------------

    async def _acquire_prompt_lock(
        self, abort_event: asyncio.Event | None, session_key: str = "__default__"
    ) -> asyncio.Lock:
        lock = self.session_lock(session_key)
        if abort_event is not None and abort_event.is_set():
            self._cleanup_session_lock_if_idle(session_key, lock)
            raise asyncio.CancelledError()
        self._session_lock_refs[session_key] = self._session_lock_refs.get(session_key, 0) + 1
        released_ref = False
        try:
            if abort_event is None or not lock.locked():
                await lock.acquire()
                released_ref = True
                return lock
            acquire_task = asyncio.create_task(lock.acquire())
            abort_task = asyncio.create_task(abort_event.wait())
            done, _pending = await asyncio.wait({acquire_task, abort_task}, return_when=asyncio.FIRST_COMPLETED)
            if acquire_task in done:
                abort_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await abort_task
                released_ref = True
                return lock
            # Abort won the race. Cancel the acquisition, but if it still
            # completed (lock freed concurrently) release what we took so
            # the lock can never leak into a permanently locked state.
            acquire_task.cancel()
            acquired = False
            with contextlib.suppress(asyncio.CancelledError):
                acquired = bool(await acquire_task)
            abort_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await abort_task
            if acquired:
                lock.release()
            raise asyncio.CancelledError()
        finally:
            if not released_ref:
                remaining = self._session_lock_refs.get(session_key, 1) - 1
                if remaining <= 0:
                    self._session_lock_refs.pop(session_key, None)
                    self._cleanup_session_lock_if_idle(session_key, lock)
                else:
                    self._session_lock_refs[session_key] = remaining

    def _release_prompt_lock(self, session_key: str, lock: asyncio.Lock) -> None:
        lock.release()
        remaining = self._session_lock_refs.get(session_key, 1) - 1
        if remaining <= 0:
            self._session_lock_refs.pop(session_key, None)
            self._cleanup_session_lock_if_idle(session_key, lock)
        else:
            self._session_lock_refs[session_key] = remaining

    async def run_turn(
        self,
        session_key: str,
        blocks: Sequence[dict[str, Any]],
        *,
        cwd: Path | str | None = None,
        settings: SessionSettings | None = None,
        resume_session_id: str | None = None,
        on_binding: Callable[[AcpSessionHandle], None] | None = None,
        timeout: float | None = None,
        abort_event: asyncio.Event | None = None,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> AgyResult:
        """Atomically ensure/recover a session, persist its binding, and prompt it."""
        async with self._client_lease():
            lock = await self._acquire_prompt_lock(abort_event, session_key)
            try:
                async with self._state_lock:
                    handle = await self._ensure_session_locked(
                        session_key,
                        cwd=cwd,
                        settings=settings,
                        resume_session_id=resume_session_id,
                    )
                if on_binding is not None:
                    on_binding(handle)
                return await self._execute_prompt_locked(
                    handle, blocks, timeout=timeout, abort_event=abort_event, on_update=on_update
                )
            finally:
                self._release_prompt_lock(session_key, lock)

    async def prompt(
        self,
        handle: AcpSessionHandle,
        blocks: Sequence[dict[str, Any]],
        *,
        timeout: float | None = None,
        abort_event: asyncio.Event | None = None,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> AgyResult:
        """Run one prompt turn on `handle` and return the bounded result."""
        async with self._client_lease():
            lock = await self._acquire_prompt_lock(abort_event, handle.key)
            try:
                async with self._state_lock:
                    client = await self._ensure_client()
                    if handle.client_ref is not client or self._sessions.get(handle.key) is not handle:
                        handle = await self._ensure_session_locked(
                            handle.key,
                            cwd=handle.cwd,
                            settings=SessionSettings(model=handle.model, thought_level=handle.thought_level, mode=None),
                            resume_session_id=handle.session_id,
                        )
                return await self._execute_prompt_locked(
                    handle, blocks, timeout=timeout, abort_event=abort_event, on_update=on_update
                )
            finally:
                self._release_prompt_lock(handle.key, lock)

    async def _execute_prompt_locked(
        self,
        handle: AcpSessionHandle,
        blocks: Sequence[dict[str, Any]],
        *,
        timeout: float | None,
        abort_event: asyncio.Event | None,
        on_update: Callable[[dict[str, Any]], None] | None,
    ) -> AgyResult:
        client = await self._ensure_client()
        if client.consume_cancel_timed_out(handle.session_id):
            async with self._state_lock:
                await self._drop_handle(handle, close_remote=False)
                await self._close_client(clear_sessions=True)
            raise AcpClientError("previous prompt cancellation timed out; session evicted — retry to resume")
        send_blocks = self._filter_blocks_for_capabilities(client, list(blocks))
        accumulator = _TurnAccumulator(extra_sink=on_update)
        self._accumulators[handle.session_id] = accumulator
        started = time.monotonic()
        try:
            reason = await client.prompt(
                handle.session_id,
                send_blocks,
                timeout=timeout if timeout is not None else self._config.timeout_s,
                cancel_grace_s=self._config.cancel_grace_s,
                abort_event=abort_event,
            )
        except BaseException:
            if client.consume_cancel_timed_out(handle.session_id):
                async with self._state_lock:
                    await self._drop_handle(handle, close_remote=False)
                    await self._close_client(clear_sessions=True)
            raise
        finally:
            self._accumulators.pop(handle.session_id, None)
        elapsed = time.monotonic() - started
        handle.last_used_s = time.monotonic()
        self._touch()
        return self._build_result(accumulator, handle, reason, elapsed)

    def _filter_blocks_for_capabilities(
        self, client: AgyAcpClient, blocks: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        init = client.initialize_result
        caps = (init.raw.get("agentCapabilities") or {}) if init else {}
        prompt_caps = caps.get("promptCapabilities") if isinstance(caps, dict) else None
        if isinstance(prompt_caps, dict) and prompt_caps.get("image") is False:
            kept = [b for b in blocks if b.get("type") != "image"]
            if not kept and len(kept) != len(blocks):
                raise AcpClientError("prompt contained only image blocks, which this agent does not accept")
            return kept
        return blocks

    def _build_result(
        self, accumulator: _TurnAccumulator, handle: AcpSessionHandle, reason: str, elapsed: float
    ) -> AgyResult:
        warnings = list(handle.warnings)
        post_text = "".join(accumulator.post_tool_parts)
        all_text = "".join(accumulator.text_parts)
        text = post_text if post_text.strip() else all_text
        if not text.strip() and accumulator.tools:
            last = list(accumulator.tools.values())[-1]
            text = f"Completed {len(accumulator.tools)} tool call(s); last: {last.get('title') or last.get('summary') or 'tool'}"
        if len(text) > _TEXT_CAP_CHARS:
            text = text[:_TEXT_CAP_CHARS] + chr(10) + "[truncated]"
            warnings.append("result text truncated")
        tool_calls = tuple(
            ToolCallSummary(
                tool_call_id=tool_id,
                title=rec["title"],
                kind=rec["kind"],
                status=rec["status"],
                summary=rec["summary"],
            )
            for tool_id, rec in accumulator.tools.items()
        )
        return AgyResult(
            text=text,
            tool_calls=tool_calls,
            stop_reason=reason,
            session_id=handle.session_id,
            warnings=tuple(warnings),
            context_used=accumulator.context_used,
            context_size=accumulator.context_size,
            elapsed_s=elapsed,
        )

    # -- doctor ----------------------------------------------------------------

    async def doctor(self) -> DoctorReport:
        argv = self.argv()
        binary = argv[0]
        found = Path(binary).is_file() or shutil.which(binary) is not None
        if not found:
            return DoctorReport(command=binary, found=False, error=f"agent binary not found: {binary}")
        async with self._client_lease():
            try:
                client = await self._ensure_client()
                assert self._client is not None
                init = client.initialize_result or await client.initialize(
                    client_name="quartz", client_version=self._client_version()
                )
                probe = await client.new_session(str(self._cwd))
                await client.close_session(probe.session_id)
                model_opt = _find_option(probe.config_options, "model")
                config_models = _option_values(model_opt)
                thought_opt = _find_option(probe.config_options, "thought_level")
                return DoctorReport(
                    command=binary,
                    found=True,
                    agent_name=init.agent_name,
                    agent_version=init.agent_version,
                    auth_method_ids=init.auth_method_ids,
                    models=config_models or probe.models,
                    modes=probe.modes,
                    thought_levels=_option_values(thought_opt),
                )
            except Exception as exc:
                tail = ""
                if self._client is not None:
                    tail = self._client.stderr_tail().strip()[-300:]
                return DoctorReport(command=binary, found=found, error=f"{type(exc).__name__}: {exc} {tail}".strip())
