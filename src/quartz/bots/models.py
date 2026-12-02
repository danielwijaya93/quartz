"""Clean-slate data models and validation for Quartz Bots v2."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Literal
from urllib.parse import urlparse

WakeUpSource = Literal["quartz", "telegram", "cron", "webhook", "poll"]
TrustLevel = Literal["owner", "untrusted"]
ApprovalDecision = Literal["allow_once", "always_allow", "deny"]
ApprovalStatus = Literal["pending", "resolved", "expired"]
TriggerType = Literal["cron", "webhook", "poll"]

_BOT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")

MIN_TRIGGER_INTERVAL_SECONDS = 60
MAX_TRIGGERS_PER_BOT = 20
MAX_MEMORY_CHARS = 4000  # ~1,000 tokens


class BotValidationError(ValueError):
    """Raised when a BotSpec or trigger update violates safety or schema rules."""


def validate_bot_id(bot_id: str) -> str:
    cleaned = bot_id.strip()
    if not _BOT_ID_RE.match(cleaned):
        raise BotValidationError(
            f"Invalid bot_id {bot_id!r}: must match ^[a-zA-Z0-9][a-zA-Z0-9._-]{{0,63}}$"
        )
    return cleaned


def validate_poll_url(url: str) -> str:
    """Validate a poll target URL and block loopback/private SSRF targets."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise BotValidationError(f"Poll URL must use http or https: {url!r}")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise BotValidationError(f"Poll URL host is blocked for SSRF safety: {host!r}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return cleaned
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
        raise BotValidationError(f"Poll URL IP {host!r} is blocked for SSRF safety")
    return cleaned


@dataclass(slots=True)
class BotIdentity:
    goal: str
    responsibility: str = ""


@dataclass(slots=True)
class BotProfile:
    avatar: str = "bot"
    color: str = "#6366f1"
    bio: str = ""


@dataclass(slots=True)
class ModelConfig:
    provider: str | None = None
    model: str | None = None
    effort: str | None = None


@dataclass(slots=True)
class QuartzChannelConfig:
    enabled: bool = True
    allow_mentions: bool = True


@dataclass(slots=True)
class TelegramChannelConfig:
    enabled: bool = False
    allowed_user_ids: list[int] = field(default_factory=list)
    notify_chat_id: int | None = None


@dataclass(slots=True)
class TriggerConfig:
    id: str
    type: TriggerType
    instruction: str = ""
    # cron
    expression: str = ""
    timezone: str = "UTC"
    # webhook
    secret_name: str = ""
    event_filter: str = ""
    # poll
    poll_url: str = ""
    interval_seconds: int = 300


@dataclass(slots=True)
class WakeUpsConfig:
    quartz: QuartzChannelConfig = field(default_factory=QuartzChannelConfig)
    telegram: TelegramChannelConfig = field(default_factory=TelegramChannelConfig)
    triggers: list[TriggerConfig] = field(default_factory=list)
    notify_target: str = ""
    quiet_runs: bool = True


@dataclass(slots=True)
class ToolsConfig:
    allowed_skills: list[str] = field(default_factory=list)
    allowed_mcps: list[str] = field(default_factory=list)


@dataclass(slots=True)
class WorkspaceConfig:
    allowed_paths: list[str] = field(default_factory=list)
    use_worktree: bool = False


@dataclass(slots=True)
class PermissionPolicy:
    auto_allow: list[str] = field(default_factory=list)
    require_approval: list[str] = field(default_factory=lambda: ["git push", "gh pr create"])


@dataclass(slots=True)
class BotSpec:
    id: str
    name: str
    identity: BotIdentity
    enabled: bool = True
    profile: BotProfile = field(default_factory=BotProfile)
    model: ModelConfig = field(default_factory=ModelConfig)
    wakeups: WakeUpsConfig = field(default_factory=WakeUpsConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    workspace: WorkspaceConfig = field(default_factory=WorkspaceConfig)
    permissions: PermissionPolicy = field(default_factory=PermissionPolicy)
    created_at: float = 0.0
    updated_at: float = 0.0

    def validate(self) -> None:
        validate_bot_id(self.id)
        if not self.name.strip():
            raise BotValidationError("Bot name must not be empty")
        if not self.identity.goal.strip():
            raise BotValidationError("Bot identity.goal must not be empty")
        validate_triggers(self.wakeups.triggers)
        for skill in self.tools.allowed_skills:
            if not _SAFE_NAME_RE.match(skill.strip()):
                raise BotValidationError(f"Invalid skill name: {skill!r}")
        for mcp_name in self.tools.allowed_mcps:
            if not _SAFE_NAME_RE.match(mcp_name.strip()):
                raise BotValidationError(f"Invalid MCP name: {mcp_name!r}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BotSpec:
        ident_raw = raw.get("identity") or {}
        prof_raw = raw.get("profile") or {}
        model_raw = raw.get("model") or {}
        wake_raw = raw.get("wakeups") or {}
        q_raw = wake_raw.get("quartz") or {}
        tg_raw = wake_raw.get("telegram") or {}
        triggers_raw = wake_raw.get("triggers") or []
        tools_raw = raw.get("tools") or {}
        ws_raw = raw.get("workspace") or {}
        perm_raw = raw.get("permissions") or {}

        return cls(
            id=str(raw["id"]),
            name=str(raw["name"]),
            enabled=bool(raw.get("enabled", True)),
            identity=BotIdentity(
                goal=str(ident_raw.get("goal", "")),
                responsibility=str(ident_raw.get("responsibility", "")),
            ),
            profile=BotProfile(
                avatar=str(prof_raw.get("avatar") or "bot"),
                color=str(prof_raw.get("color") or "#6366f1"),
                bio=str(prof_raw.get("bio") or ""),
            ),
            model=ModelConfig(
                provider=str(model_raw["provider"]) if model_raw.get("provider") else None,
                model=str(model_raw["model"]) if model_raw.get("model") else None,
                effort=str(model_raw["effort"]) if model_raw.get("effort") else None,
            ),
            wakeups=WakeUpsConfig(
                quartz=QuartzChannelConfig(
                    enabled=bool(q_raw.get("enabled", True)),
                    allow_mentions=bool(q_raw.get("allow_mentions", True)),
                ),
                telegram=TelegramChannelConfig(
                    enabled=bool(tg_raw.get("enabled", False)),
                    allowed_user_ids=[int(x) for x in (tg_raw.get("allowed_user_ids") or [])],
                    notify_chat_id=(
                        int(tg_raw["notify_chat_id"])
                        if tg_raw.get("notify_chat_id") is not None
                        else None
                    ),
                ),
                triggers=[
                    TriggerConfig(
                        id=str(t["id"]),
                        type=t["type"],
                        instruction=str(t.get("instruction", "")),
                        expression=str(t.get("expression", "")),
                        timezone=str(t.get("timezone", "UTC")),
                        secret_name=str(t.get("secret_name", "")),
                        event_filter=str(t.get("event_filter", "")),
                        poll_url=str(t.get("poll_url", "")),
                        interval_seconds=int(t.get("interval_seconds", 300)),
                    )
                    for t in triggers_raw
                    if isinstance(t, dict)
                ],
                notify_target=str(wake_raw.get("notify_target", "")),
                quiet_runs=bool(wake_raw.get("quiet_runs", True)),
            ),
            tools=ToolsConfig(
                allowed_skills=[str(x) for x in (tools_raw.get("allowed_skills") or [])],
                allowed_mcps=[str(x) for x in (tools_raw.get("allowed_mcps") or [])],
            ),
            workspace=WorkspaceConfig(
                allowed_paths=[str(x) for x in (ws_raw.get("allowed_paths") or [])],
                use_worktree=bool(ws_raw.get("use_worktree", False)),
            ),
            permissions=PermissionPolicy(
                auto_allow=[str(x) for x in (perm_raw.get("auto_allow") or [])],
                require_approval=[
                    str(x)
                    for x in (perm_raw.get("require_approval") or ["git push", "gh pr create"])
                ],
            ),
            created_at=float(raw.get("created_at", 0.0)),
            updated_at=float(raw.get("updated_at", 0.0)),
        )


def validate_triggers(triggers: list[TriggerConfig]) -> None:
    if len(triggers) > MAX_TRIGGERS_PER_BOT:
        raise BotValidationError(f"Too many triggers ({len(triggers)} > {MAX_TRIGGERS_PER_BOT})")
    seen_ids: set[str] = set()
    for trig in triggers:
        tid = trig.id.strip()
        if not tid or tid in seen_ids:
            raise BotValidationError(f"Duplicate or empty trigger id: {trig.id!r}")
        seen_ids.add(tid)
        if trig.type == "cron":
            if not trig.expression.strip():
                raise BotValidationError(f"Cron trigger {tid!r} requires an expression")
        elif trig.type == "poll":
            if trig.interval_seconds < MIN_TRIGGER_INTERVAL_SECONDS:
                raise BotValidationError(
                    f"Poll trigger {tid!r} interval {trig.interval_seconds}s is below "
                    f"minimum {MIN_TRIGGER_INTERVAL_SECONDS}s"
                )
            if trig.poll_url.strip():
                validate_poll_url(trig.poll_url)
        elif trig.type == "webhook":
            pass
        else:
            raise BotValidationError(f"Unknown trigger type: {trig.type!r}")


@dataclass(slots=True)
class WakeUpEvent:
    event_id: str
    bot_id: str
    source: WakeUpSource
    sender: str
    thread_key: str
    trust_level: TrustLevel
    payload: str
    reply_to: str | None = None
    created_at: float = 0.0


@dataclass(slots=True)
class BotSnapshot:
    id: int
    bot_id: str
    spec_json: str
    memory_md: str
    reason: str
    actor: str
    created_at: float


@dataclass(slots=True)
class ApprovalRequest:
    request_id: str
    bot_id: str
    channel: str
    thread_key: str
    action: str
    status: ApprovalStatus = "pending"
    decision: ApprovalDecision | None = None
    actor: str | None = None
    expires_at: float = 0.0
    created_at: float = 0.0
    resolved_at: float | None = None


@dataclass(slots=True)
class BotWakeupRun:
    run_id: str
    bot_id: str
    source: WakeUpSource
    sender: str
    trust_level: TrustLevel
    status: str
    summary: str = ""
    created_at: float = 0.0
    finished_at: float | None = None


GroupSenderType = Literal["user", "bot", "system"]


@dataclass(slots=True)
class BotGroup:
    group_id: str
    name: str
    bot_ids: list[str]
    paused: bool = False
    max_bot_turns: int = 4
    consecutive_bot_turns: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0

    def validate(self) -> None:
        if not self.name.strip():
            raise BotValidationError("Group name must not be empty")
        cleaned = [validate_bot_id(bid) for bid in self.bot_ids]
        if len(dict.fromkeys(cleaned)) != len(cleaned):
            raise BotValidationError("Group members must be unique")
        if len(cleaned) < 2 or len(cleaned) > 6:
            raise BotValidationError("Group chat must have between 2 and 6 bots")
        if self.max_bot_turns < 1 or self.max_bot_turns > 20:
            raise BotValidationError("max_bot_turns must be between 1 and 20")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class BotGroupMessage:
    id: int
    group_id: str
    sender_type: GroupSenderType
    sender_id: str
    content: str
    reply_to_id: int | None = None
    mentions: list[str] = field(default_factory=list)
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
