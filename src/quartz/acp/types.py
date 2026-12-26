"""Typed contracts for driving an external ACP agent from Quartz.

The shapes here mirror the Agent Client Protocol (ACP) v1 wire objects
Quartz actually consumes: session settings (model / thought level /
mode), permission requests from the agent, bounded tool-call summaries
reported back to the caller, and the doctor report used by
`quartz acp doctor`. Everything is plain dataclasses decoded from
JSON dicts at the client boundary -- no protocol framework types leak
into the rest of Quartz.
"""

from __future__ import annotations

import dataclasses
from typing import Any

__all__ = [
    "AcpConfig",
    "AgyResult",
    "DoctorReport",
    "PermissionDecision",
    "PermissionPolicy",
    "PermissionRequest",
    "SessionSettings",
    "ToolCallSummary",
]


@dataclasses.dataclass(frozen=True)
class PermissionPolicy:
    """Master switches per tool-call kind for non-interactive permission replies.

    A kind must be enabled here *and* satisfy the session-mode rule in
    the manager (edits need `accept-edits`/`auto`; executes need
    `auto`) before Quartz answers `allow_once`. Unknown kinds are
    always rejected.
    """

    read: bool = True
    search: bool = True
    think: bool = True
    fetch: bool = True
    edit: bool = True
    execute: bool = True

    def allows_kind(self, kind: str) -> bool:
        return bool(getattr(self, kind, False)) if kind in self.__dataclass_fields__ else False

    def to_dict(self) -> dict[str, bool]:
        return {name: bool(getattr(self, name)) for name in self.__dataclass_fields__}


@dataclasses.dataclass(frozen=True)
class AcpConfig:
    """User configuration for the ACP agent bridge (`~/.quartz/acp.json`)."""

    enabled: bool = True
    command: str = "agy"
    args: tuple[str, ...] = ()
    agent: str | None = None
    model: str | None = None
    thought_level: str | None = None
    mode: str = "auto"
    timeout_s: float = 1800.0
    cancel_grace_s: float = 3.0
    idle_process_timeout_s: float = 1800.0
    permission_policy: PermissionPolicy = dataclasses.field(default_factory=PermissionPolicy)

    def resolve_command(self) -> str:
        """Resolve the agent binary path, tolerating bare names and `~`.

        Gateway services often run with a minimal PATH that lacks the
        user's local bin directory, so a bare name falls back to
        `~/.local/bin/<name>` when that file exists.
        """
        import os
        import shutil
        from pathlib import Path

        expanded = os.path.expandvars(os.path.expanduser(str(self.command).strip()))
        if not expanded:
            expanded = "agy"
        if os.sep in expanded:
            return expanded
        found = shutil.which(expanded)
        if found:
            return found
        fallback = Path.home() / ".local" / "bin" / expanded
        if fallback.is_file():
            return str(fallback)
        return expanded


@dataclasses.dataclass(frozen=True)
class SessionSettings:
    """Per-session agent settings (model / thought level / mode).

    Model and thought level are pinned per thread for prompt-cache
    stability. Mode is deliberately not pinned: ``None`` means "use the
    live config mode", filled in by the manager, so config changes apply
    to existing threads on their next turn.
    """

    model: str | None = None
    thought_level: str | None = None
    mode: str | None = None


@dataclasses.dataclass(frozen=True)
class ToolCallSummary:
    """One bounded tool-call record assembled from ACP session updates."""

    tool_call_id: str = ""
    title: str = ""
    kind: str = ""
    status: str = ""
    summary: str = ""


@dataclasses.dataclass(frozen=True)
class PermissionRequest:
    """A `session/request_permission` reverse request from the agent."""

    session_id: str
    tool_call_id: str
    title: str
    kind: str
    options: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class PermissionDecision:
    """Quartz's reply to a permission request (`selected` or `cancelled`)."""

    outcome: str = "cancelled"
    option_id: str | None = None

    @classmethod
    def selected(cls, option_id: str) -> PermissionDecision:
        return cls(outcome="selected", option_id=option_id)

    @classmethod
    def cancelled(cls) -> PermissionDecision:
        return cls(outcome="cancelled", option_id=None)

    def to_wire(self) -> dict[str, Any]:
        if self.outcome == "selected" and self.option_id:
            return {"outcome": {"outcome": "selected", "optionId": self.option_id}}
        return {"outcome": {"outcome": "cancelled"}}


def _coerce_elapsed(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


@dataclasses.dataclass(frozen=True)
class AgyResult:
    """The bounded result of one ACP prompt turn."""

    text: str = ""
    tool_calls: tuple[ToolCallSummary, ...] = ()
    stop_reason: str = ""
    session_id: str = ""
    warnings: tuple[str, ...] = ()
    context_used: int | None = None
    context_size: int | None = None
    elapsed_s: float = 0.0
    # True when the agent emitted user-visible text after its last tool
    # call. False marks a silent turn (no post-tool reply), including the
    # case where only pre-tool narration was emitted.
    has_post_tool_text: bool = True

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> AgyResult:
        raw = data if isinstance(data, dict) else {}
        calls: list[ToolCallSummary] = []
        for item in raw.get("tool_calls") or []:
            if isinstance(item, dict):
                calls.append(
                    ToolCallSummary(
                        tool_call_id=str(item.get("tool_call_id") or ""),
                        title=str(item.get("title") or ""),
                        kind=str(item.get("kind") or ""),
                        status=str(item.get("status") or ""),
                        summary=str(item.get("summary") or ""),
                    )
                )
        warnings_raw = raw.get("warnings") or []
        raw_post = raw.get("has_post_tool_text")
        has_post = raw_post if isinstance(raw_post, bool) else bool(str(raw.get("text") or "").strip())
        return cls(
            text=str(raw.get("text") or ""),
            tool_calls=tuple(calls),
            stop_reason=str(raw.get("stop_reason") or ""),
            session_id=str(raw.get("session_id") or ""),
            warnings=tuple(str(w) for w in warnings_raw) if isinstance(warnings_raw, (list, tuple)) else (),
            context_used=raw.get("context_used") if isinstance(raw.get("context_used"), int) else None,
            context_size=raw.get("context_size") if isinstance(raw.get("context_size"), int) else None,
            elapsed_s=_coerce_elapsed(raw.get("elapsed_s")),
            has_post_tool_text=has_post,
        )


@dataclasses.dataclass(frozen=True)
class DoctorReport:
    """Result of a no-prompt ACP health probe (`quartz acp doctor`)."""

    command: str = ""
    found: bool = False
    agent_name: str | None = None
    agent_version: str | None = None
    auth_method_ids: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    modes: tuple[str, ...] = ()
    thought_levels: tuple[str, ...] = ()
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)
