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


class GlobalAgentsUpdateRequest(_WireModel):
    content: str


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


class BotCreateRequest(_WireModel):
    name: str
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    rich_ui: bool = Field(default=True, alias="richUi")
    push_notifications: bool = Field(default=True, alias="pushNotifications")
    allowed_mcps: list[str] | None = Field(default=None, alias="allowedMcps")
    allowed_skills: list[str] | None = Field(default=None, alias="allowedSkills")
    agents_md: str | None = Field(default=None, alias="agentsMd")


class BotUpdateRequest(_WireModel):
    name: str | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    rich_ui: bool | None = Field(default=None, alias="richUi")
    push_notifications: bool | None = Field(default=None, alias="pushNotifications")
    allowed_mcps: list[str] | None = Field(default=None, alias="allowedMcps")
    allowed_skills: list[str] | None = Field(default=None, alias="allowedSkills")
    agents_md: str | None = Field(default=None, alias="agentsMd")


REST_REQUEST_MODELS: tuple[type[BaseModel], ...] = (
    BotCreateRequest,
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
    BotUpdateRequest,
)
