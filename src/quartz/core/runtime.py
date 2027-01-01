"""Mutable runtime state, persistence, and compaction for an agent session."""

from __future__ import annotations

import contextlib
import dataclasses
import logging
from pathlib import Path
from typing import Any, overload

from quartz.core.compact import (
    CompactionResult,
    compact_messages,
    estimate_context_tokens,
    estimate_text_tokens,
)
from quartz.core.images import ImageAttachment
from quartz.core.loop import TurnUsage
from quartz.core.scratch import session_scratch_dir
from quartz.core.session import Session
from quartz.kernel.base import CellResult, Kernel
from quartz.providers.base import LLMProvider

logger = logging.getLogger(__name__)

__all__ = ["AgentRuntime", "ModelConfig", "RuntimeOptions", "SessionState", "ViewConfig"]


class _Delegate[T]:
    """Typed property descriptor forwarding attribute access to a sub-config dataclass."""

    def __init__(self, target: str, attr: str) -> None:
        self._target = target
        self._attr = attr

    @overload
    def __get__(self, obj: None, objtype: type[Any] | None = None) -> _Delegate[T]: ...

    @overload
    def __get__(self, obj: Any, objtype: type[Any] | None = None) -> T: ...

    def __get__(self, obj: Any, objtype: type[Any] | None = None) -> Any:
        if obj is None:
            return self
        return getattr(getattr(obj, self._target), self._attr)

    def __set__(self, obj: Any, value: T) -> None:
        setattr(getattr(obj, self._target), self._attr, value)


@dataclasses.dataclass
class ModelConfig:
    """Provider, model, prompt, and context/compaction budget configuration."""

    provider_name: str
    model: str
    effort: str
    system_prompt: str
    max_context_tokens: int
    compact_reserve_tokens: int
    keep_recent_tokens: int


@dataclasses.dataclass
class RuntimeOptions:
    """Transport and execution-loop behavior flags for an agent runtime."""

    headless: bool = False
    channel: bool = False
    progress_every: int = 0
    notifications: bool = True
    meter: bool = True


@dataclasses.dataclass
class ViewConfig:
    """Presentation and display preferences for a front-end view."""

    verbose: bool = False
    plain_output: bool = False


@dataclasses.dataclass
class SessionState:
    """Transcript history, usage, and snapshot persistence for an active session."""

    session: Session
    messages: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    usage: TurnUsage = dataclasses.field(default_factory=TurnUsage)
    cell_history: list[tuple[str, CellResult, float]] = dataclasses.field(default_factory=list)
    total_elapsed_s: float = 0.0
    turn_count: int = 0


class AgentRuntime:
    """Orchestrates execution context, session persistence, and view configuration."""

    cwd: Path
    kernel: Kernel
    client: LLMProvider
    model_config: ModelConfig
    options: RuntimeOptions
    session_state: SessionState
    view_config: ViewConfig
    pending_images: list[ImageAttachment]
    session_lock: Any

    provider_name: _Delegate[str] = _Delegate("model_config", "provider_name")
    model: _Delegate[str] = _Delegate("model_config", "model")
    effort: _Delegate[str] = _Delegate("model_config", "effort")
    system_prompt: _Delegate[str] = _Delegate("model_config", "system_prompt")
    max_context_tokens: _Delegate[int] = _Delegate("model_config", "max_context_tokens")
    compact_reserve_tokens: _Delegate[int] = _Delegate("model_config", "compact_reserve_tokens")
    keep_recent_tokens: _Delegate[int] = _Delegate("model_config", "keep_recent_tokens")

    headless: _Delegate[bool] = _Delegate("options", "headless")
    channel: _Delegate[bool] = _Delegate("options", "channel")
    progress_every: _Delegate[int] = _Delegate("options", "progress_every")
    notifications: _Delegate[bool] = _Delegate("options", "notifications")
    meter: _Delegate[bool] = _Delegate("options", "meter")

    active_session: _Delegate[Session] = _Delegate("session_state", "session")
    messages: _Delegate[list[dict[str, Any]]] = _Delegate("session_state", "messages")
    usage_stats: _Delegate[TurnUsage] = _Delegate("session_state", "usage")
    cell_history: _Delegate[list[tuple[str, CellResult, float]]] = _Delegate("session_state", "cell_history")
    total_elapsed_s: _Delegate[float] = _Delegate("session_state", "total_elapsed_s")
    turn_count: _Delegate[int] = _Delegate("session_state", "turn_count")

    verbose: _Delegate[bool] = _Delegate("view_config", "verbose")
    plain_output: _Delegate[bool] = _Delegate("view_config", "plain_output")

    def __init__(
        self,
        cwd: Path,
        kernel: Kernel,
        client: LLMProvider,
        provider_name: str,
        model: str,
        effort: str,
        system_prompt: str,
        active_session: Session,
        messages: list[dict[str, Any]],
        usage_stats: TurnUsage,
        max_context_tokens: int,
        compact_reserve_tokens: int,
        keep_recent_tokens: int,
        verbose: bool = False,
        plain_output: bool = False,
        headless: bool = False,
        channel: bool = False,
        progress_every: int = 0,
        notifications: bool = True,
        session_state: SessionState | None = None,
        view_config: ViewConfig | None = None,
        cell_history: list[tuple[str, CellResult, float]] | None = None,
        pending_images: list[ImageAttachment] | None = None,
        total_elapsed_s: float = 0.0,
        turn_count: int = 0,
        meter: bool = True,
    ) -> None:
        self._init_from_parts(
            cwd=cwd,
            kernel=kernel,
            client=client,
            model_config=ModelConfig(
                provider_name=provider_name,
                model=model,
                effort=effort,
                system_prompt=system_prompt,
                max_context_tokens=max_context_tokens,
                compact_reserve_tokens=compact_reserve_tokens,
                keep_recent_tokens=keep_recent_tokens,
            ),
            session_state=session_state
            if session_state is not None
            else SessionState(
                session=active_session,
                messages=messages,
                usage=usage_stats,
                cell_history=cell_history if cell_history is not None else [],
                total_elapsed_s=total_elapsed_s,
                turn_count=turn_count,
            ),
            view_config=view_config
            if view_config is not None
            else ViewConfig(verbose=verbose, plain_output=plain_output),
            options=RuntimeOptions(
                headless=headless,
                channel=channel,
                progress_every=progress_every,
                notifications=notifications,
                meter=meter,
            ),
            pending_images=pending_images if pending_images is not None else [],
        )

    def _init_from_parts(
        self,
        *,
        cwd: Path,
        kernel: Kernel,
        client: LLMProvider,
        model_config: ModelConfig,
        session_state: SessionState,
        view_config: ViewConfig,
        options: RuntimeOptions,
        pending_images: list[ImageAttachment],
    ) -> None:
        self.cwd = cwd
        self.kernel = kernel
        self.client = client
        self.model_config = model_config
        self.session_state = session_state
        self.view_config = view_config
        self.options = options
        self.pending_images = pending_images
        self.session_lock = None

    @classmethod
    def from_configs(
        cls,
        cwd: Path,
        kernel: Kernel,
        client: LLMProvider,
        model_config: ModelConfig,
        session_state: SessionState,
        view_config: ViewConfig | None = None,
        options: RuntimeOptions | None = None,
        pending_images: list[ImageAttachment] | None = None,
    ) -> AgentRuntime:
        """Construct an `AgentRuntime` from structured config dataclasses."""
        runtime = cls.__new__(cls)
        runtime._init_from_parts(
            cwd=cwd,
            kernel=kernel,
            client=client,
            model_config=model_config,
            session_state=session_state,
            view_config=view_config if view_config is not None else ViewConfig(),
            options=options if options is not None else RuntimeOptions(),
            pending_images=pending_images if pending_images is not None else [],
        )
        return runtime

    @property
    def scratch_dir(self) -> Path | None:
        """Per-session scratch directory for the active session (not created on read)."""
        session = getattr(self, "active_session", None)
        session_id = getattr(session, "id", None)
        if not isinstance(session_id, str) or not session_id.strip():
            return None
        return session_scratch_dir(session_id, create=False)

    def rebuild_system_prompt(self) -> str:
        """Rebuild and store ``system_prompt`` with current cwd, flags, MCP, and scratch."""
        from quartz.core.prompt import build_system_prompt
        from quartz.settings import load_settings

        prompt = build_system_prompt(
            self.cwd,
            headless=self.headless,
            channel=self.channel,
            meter=self.meter,
            scratch_dir=self.scratch_dir,
            no_reply_enabled=load_settings().no_reply_enabled,
        )
        self.system_prompt = prompt
        return prompt

    def attach_session_lock(self, lock: Any) -> None:
        """Register the currently held `SessionLock` so session switches can hand it off cleanly."""
        self.session_lock = lock

    def release_session_lock(self) -> None:
        """Release and clear the currently held `SessionLock`, if any."""
        lock = getattr(self, "session_lock", None)
        self.session_lock = None
        if lock is not None:
            with contextlib.suppress(Exception):
                lock.release()

    def swap_session_lock(self, new_session: Session) -> None:
        """Acquire a lock on *new_session* and release the previous lock when lock tracking is active."""
        old_lock = getattr(self, "session_lock", None)
        if old_lock is None:
            return
        if getattr(old_lock, "session_id", None) == getattr(new_session, "id", None):
            return
        new_lock = new_session.acquire_lock()
        self.session_lock = new_lock
        with contextlib.suppress(Exception):
            old_lock.release()

    def sync_session_scratch(self) -> Path | None:
        """Bind the active session's scratch directory and session ID into the kernel and system prompt."""
        sdir = self.scratch_dir
        session = getattr(self, "active_session", None)
        sid = getattr(session, "id", None)
        if self.kernel is not None:
            configure_fn = getattr(self.kernel, "configure", None)
            if callable(configure_fn):
                cfg_kwargs: dict[str, Any] = {}
                if sdir is not None:
                    cfg_kwargs["scratch_dir"] = sdir
                if isinstance(sid, str) and sid.strip():
                    if self.channel:
                        cfg_kwargs["session_id"] = sid
                    else:
                        cfg_kwargs["env_session_id"] = sid
                if cfg_kwargs:
                    try:
                        configure_fn(**cfg_kwargs)
                    except TypeError:
                        if sdir is not None:
                            with contextlib.suppress(TypeError):
                                configure_fn(scratch_dir=sdir)
        self.rebuild_system_prompt()
        return sdir

    def persist(self, *, compacted: bool = False) -> None:
        """Persist conversation messages and usage statistics with a single index sync."""
        has_usage = self.usage_stats.prompt_tokens > 0 or self.usage_stats.total_prompt_tokens > 0
        try:
            self.active_session.save_messages(self.messages, compacted=compacted, sync=not has_usage)
        except TypeError:
            self.active_session.save_messages(self.messages, compacted=compacted)
        if has_usage:
            self.active_session.save_usage(self.usage_stats.to_dict(), sync=True)

    async def compact(self, focus: str | None = None) -> CompactionResult:
        """Compact older messages while keeping the kernel alive."""
        import asyncio

        result = await compact_messages(
            self.client,
            self.model,
            self.messages,
            self.kernel,
            keep_recent_tokens=self.keep_recent_tokens,
            focus=focus,
        )
        self.messages = result.messages
        if result.changed:
            self.usage_stats.prompt_tokens = estimate_context_tokens(self.messages) + estimate_text_tokens(
                self.system_prompt
            )
            await asyncio.to_thread(self.persist, compacted=True)
        return result
