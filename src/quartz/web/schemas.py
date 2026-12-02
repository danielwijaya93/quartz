"""Pydantic v2 wire schemas for `quartz web` WebSocket and REST payloads."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, StrictInt, TypeAdapter


class _WireModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")


def _coerce_optional_str(value: Any) -> str | None:
    """Coerce non-string vendor extensions (e.g. `hello.systemPromptAppend`) to None."""
    return value.strip() if isinstance(value, str) else None


# ------------------------------------------------------------------ shared types

PermissionDecision = Literal["allow_once", "allow_session", "reject"]
CommandResultKind = Literal["text", "list", "error", "needs_terminal"]
BotTriggerType = Literal["cron", "webhook", "poll"]
BotApprovalDecision = Literal["allow_once", "always_allow", "deny"]


class ImageAttachmentPayload(_WireModel):
    mime_type: str = Field(alias="mimeType")
    data: str


class FileAttachmentPayload(_WireModel):
    id: str
    name: str
    mime_type: str = Field(alias="mimeType")
    size: int
    url: str


class CommandItemPayload(_WireModel):
    label: str
    detail: str | None = None


class CommandResultPayload(_WireModel):
    kind: CommandResultKind
    title: str | None = None
    body: str | None = None
    items: list[CommandItemPayload] | None = None
    message: str | None = None


class PendingPermissionPayload(_WireModel):
    request_id: str = Field(alias="requestId")
    tool: str
    command: str
    cwd: str
    scope: str


# ------------------------------------------------------- client -> server WS frames


class HelloFrame(_WireModel):
    type: Literal["hello"]
    client_version: int = Field(default=1, alias="clientVersion")
    system_prompt_append: Annotated[str | None, BeforeValidator(_coerce_optional_str)] = Field(
        default=None, alias="systemPromptAppend"
    )
    cwd: str | None = None
    session_id: str | None = Field(default=None, alias="sessionId")


class PromptFrame(_WireModel):
    type: Literal["prompt"]
    text: str = ""
    images: list[ImageAttachmentPayload] | None = None


class SteerFrame(_WireModel):
    type: Literal["steer"]
    text: str = ""


class CancelFrame(_WireModel):
    type: Literal["cancel"]


class CommandFrame(_WireModel):
    type: Literal["command"]
    name: str = ""
    arg: str | None = None


class NewSessionFrame(_WireModel):
    type: Literal["new_session"]
    cwd: str | None = None
    system_prompt_append: Annotated[str | None, BeforeValidator(_coerce_optional_str)] = Field(
        default=None, alias="systemPromptAppend"
    )


class LoadSessionFrame(_WireModel):
    type: Literal["load_session"]
    session_id: str = Field(default="", alias="sessionId")
    system_prompt_append: Annotated[str | None, BeforeValidator(_coerce_optional_str)] = Field(
        default=None, alias="systemPromptAppend"
    )


class TrustProjectFrame(_WireModel):
    type: Literal["trust_project"]


class SetSandboxFrame(_WireModel):
    type: Literal["set_sandbox"]
    enabled: StrictBool


class SetRichUiFrame(_WireModel):
    type: Literal["set_rich_ui"]
    enabled: StrictBool
    system_prompt_append: Annotated[str | None, BeforeValidator(_coerce_optional_str)] = Field(
        default=None, alias="systemPromptAppend"
    )


class SetProgressEveryFrame(_WireModel):
    type: Literal["set_progress_every"]
    value: StrictInt | None = None


class SetBackgroundCheckEveryFrame(_WireModel):
    type: Literal["set_background_check_every"]
    value: StrictInt | None = None


class PermissionResponseFrame(_WireModel):
    type: Literal["permission_response"]
    request_id: str = Field(default="", alias="requestId")
    decision: PermissionDecision = "reject"


class BotApprovalResponseFrame(_WireModel):
    type: Literal["bot_approval_response"]
    request_id: str = Field(default="", alias="requestId")
    decision: BotApprovalDecision = "deny"


class ActiveSessionDismissFrame(_WireModel):
    type: Literal["active_session_dismiss"]
    session_id: str = Field(default="", alias="sessionId")


class ActiveSessionsClearReadFrame(_WireModel):
    type: Literal["active_sessions_clear_read"]


class NotificationsReadFrame(_WireModel):
    type: Literal["notifications_read"]


class WatcherConfigureFrame(_WireModel):
    type: Literal["watcher_configure"]
    mode: Literal["auto", "goal", "loop", "off"] | None = None
    goal: str | None = None
    prompt_template: str | None = Field(default=None, alias="promptTemplate")
    delay_seconds: int | None = Field(default=None, alias="delaySeconds", ge=0, le=3600)
    max_turns: int | None = Field(default=None, alias="maxTurns", ge=1, le=100)


class WatcherActionFrame(_WireModel):
    type: Literal["watcher_action"]
    action: Literal["continue_now", "cancel_countdown", "pause", "resume", "clear"]


class PingFrame(_WireModel):
    type: Literal["ping"]


ClientFrame = Annotated[
    HelloFrame
    | PromptFrame
    | SteerFrame
    | CancelFrame
    | CommandFrame
    | NewSessionFrame
    | LoadSessionFrame
    | TrustProjectFrame
    | SetSandboxFrame
    | SetRichUiFrame
    | SetProgressEveryFrame
    | SetBackgroundCheckEveryFrame
    | PermissionResponseFrame
    | BotApprovalResponseFrame
    | ActiveSessionDismissFrame
    | ActiveSessionsClearReadFrame
    | NotificationsReadFrame
    | WatcherConfigureFrame
    | WatcherActionFrame
    | PingFrame,
    Field(discriminator="type"),
]

CLIENT_FRAME_TYPES: frozenset[str] = frozenset(
    {
        "hello",
        "prompt",
        "steer",
        "cancel",
        "command",
        "new_session",
        "load_session",
        "trust_project",
        "set_sandbox",
        "set_rich_ui",
        "set_progress_every",
        "set_background_check_every",
        "permission_response",
        "bot_approval_response",
        "active_session_dismiss",
        "active_sessions_clear_read",
        "notifications_read",
        "watcher_configure",
        "watcher_action",
        "ping",
    }
)

_CLIENT_FRAME_ADAPTER: TypeAdapter[ClientFrame] = TypeAdapter(ClientFrame)


def parse_client_frame(raw: dict[str, Any]) -> ClientFrame:
    """Validate and parse a raw JSON object into a typed `ClientFrame`."""
    return _CLIENT_FRAME_ADAPTER.validate_python(raw)


# ----------------------------------------------------------- REST request schemas


class AuthLoginRequest(_WireModel):
    token: str


class SettingsUpdateRequest(_WireModel):
    key: str
    value: str = ""


class McpToggleRequest(_WireModel):
    enabled: StrictBool
    name: str | None = None
    all: bool = False


class McpAddRequest(_WireModel):
    name: str
    transport: Literal["stdio", "http"] = "stdio"
    url: str | None = None
    headers: dict[str, str] | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    cwd: str | None = None
    enabled: bool = True


class McpRemoveRequest(_WireModel):
    name: str


class SessionIdRequest(_WireModel):
    session_id: str = Field(alias="sessionId")


class SessionRenameRequest(_WireModel):
    session_id: str = Field(alias="sessionId")
    title: str


class WorkspacePathRequest(_WireModel):
    cwd: str


class MkdirRequest(_WireModel):
    path: str | None = None
    name: str


class ModelSelectRequest(_WireModel):
    provider: str
    model: str | None = None
    effort: str | None = None
    session_id: str | None = Field(default=None, alias="sessionId")


class BotIdentityPayload(_WireModel):
    goal: str
    responsibility: str = ""


class BotProfilePayload(_WireModel):
    avatar: str = "bot"
    color: str = "#6366f1"
    bio: str = ""


class BotModelPayload(_WireModel):
    provider: str | None = None
    model: str | None = None
    effort: str | None = None


class BotQuartzChannelPayload(_WireModel):
    enabled: bool = True
    allow_mentions: bool = Field(default=True, alias="allowMentions")


class BotTelegramChannelPayload(_WireModel):
    enabled: bool = False
    allowed_user_ids: list[int] = Field(default_factory=list, alias="allowedUserIds")
    notify_chat_id: int | None = Field(default=None, alias="notifyChatId")


class BotTriggerPayload(_WireModel):
    id: str
    type: BotTriggerType
    instruction: str = ""
    expression: str = ""
    timezone: str = "UTC"
    secret_name: str = Field(default="", alias="secretName")
    event_filter: str = Field(default="", alias="eventFilter")
    poll_url: str = Field(default="", alias="pollUrl")
    interval_seconds: int = Field(default=300, alias="intervalSeconds")


class BotWakeUpsPayload(_WireModel):
    quartz: BotQuartzChannelPayload = Field(default_factory=BotQuartzChannelPayload)
    telegram: BotTelegramChannelPayload = Field(default_factory=BotTelegramChannelPayload)
    triggers: list[BotTriggerPayload] = Field(default_factory=list)
    notify_target: str = Field(default="", alias="notifyTarget")
    quiet_runs: bool = Field(default=True, alias="quietRuns")


class BotToolsPayload(_WireModel):
    allowed_skills: list[str] = Field(default_factory=list, alias="allowedSkills")
    allowed_mcps: list[str] = Field(default_factory=list, alias="allowedMcps")


class BotWorkspacePayload(_WireModel):
    allowed_paths: list[str] = Field(default_factory=list, alias="allowedPaths")
    use_worktree: bool = Field(default=False, alias="useWorktree")


class BotPermissionPolicyPayload(_WireModel):
    auto_allow: list[str] = Field(default_factory=list, alias="autoAllow")
    require_approval: list[str] = Field(
        default_factory=lambda: ["git push", "gh pr create"],
        alias="requireApproval",
    )


class BotCreateRequest(_WireModel):
    id: str | None = None
    name: str
    enabled: bool = True
    identity: BotIdentityPayload
    profile: BotProfilePayload = Field(default_factory=BotProfilePayload)
    model: BotModelPayload = Field(default_factory=BotModelPayload)
    wakeups: BotWakeUpsPayload = Field(default_factory=BotWakeUpsPayload)
    tools: BotToolsPayload = Field(default_factory=BotToolsPayload)
    workspace: BotWorkspacePayload = Field(default_factory=BotWorkspacePayload)
    permissions: BotPermissionPolicyPayload = Field(default_factory=BotPermissionPolicyPayload)
    secrets: dict[str, str] = Field(default_factory=dict)
    memory_md: str = Field(default="", alias="memoryMd")


class BotPatchRequest(_WireModel):
    name: str | None = None
    enabled: StrictBool | None = None
    identity: BotIdentityPayload | None = None
    profile: BotProfilePayload | None = None
    model: BotModelPayload | None = None
    wakeups: BotWakeUpsPayload | None = None
    tools: BotToolsPayload | None = None
    workspace: BotWorkspacePayload | None = None
    permissions: BotPermissionPolicyPayload | None = None
    secrets: dict[str, str] | None = None
    reason: str | None = None


class BotMemoryUpdateRequest(_WireModel):
    memory_md: str = Field(alias="memoryMd")
    reason: str = "user memory update"


class BotApprovalResolveRequest(_WireModel):
    decision: BotApprovalDecision
    actor: str = "user"


class BotCreatorDraftRequest(_WireModel):
    prompt: str
    name: str | None = None
    id: str | None = None
    default_cwd: str | None = Field(default=None, alias="defaultCwd")


REST_REQUEST_MODELS: tuple[type[BaseModel], ...] = (
    AuthLoginRequest,
    SettingsUpdateRequest,
    McpToggleRequest,
    McpAddRequest,
    McpRemoveRequest,
    SessionIdRequest,
    SessionRenameRequest,
    WorkspacePathRequest,
    MkdirRequest,
    ModelSelectRequest,
    BotCreateRequest,
    BotPatchRequest,
    BotMemoryUpdateRequest,
    BotApprovalResolveRequest,
    BotCreatorDraftRequest,
)
