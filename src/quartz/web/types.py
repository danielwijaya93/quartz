"""Typed internal route and session payloads for `quartz web`."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

__all__ = [
    "ActiveSessionEntry",
    "ActiveSessionWireItem",
    "BotApprovalPayload",
    "BotSnapshotPayload",
    "BotWakeupRunPayload",
    "McpServerEntry",
    "McpServerSpec",
    "McpSnapshotPayload",
    "ProviderDescriptorPayload",
    "SerializedBotPayload",
    "SessionJobEntry",
    "SettingsValuesPayload",
]


class ActiveSessionEntry(TypedDict):
    sessionId: str
    cwd: str
    title: str | None
    kind: str
    read: bool
    updatedAt: str
    _seq: int
    isBot: NotRequired[bool]
    preview: NotRequired[str]


class ActiveSessionWireItem(TypedDict):
    sessionId: str
    cwd: str
    kind: str
    read: bool
    updatedAt: str
    title: NotRequired[str]
    preview: NotRequired[str]


class SettingsValuesPayload(TypedDict):
    reserve: int
    keep: int
    progress: int
    bg: int
    idle: int
    notifications: bool
    notifyTurn: bool
    notifyApproval: bool
    notifyBackground: bool
    notifyError: bool
    richUi: bool
    sandboxEnvPassthrough: str
    botMaxConsecutiveErrors: int
    watcherProvider: str
    watcherModel: str
    watcherAntistallDefault: bool
    watcherDelaySeconds: int
    watcherDefaultMaxTurns: int
    watcherAntistallMaxNudges: int
    watcherDefaultPrompt: str
    autoRenameEnabled: bool


class McpServerEntry(TypedDict):
    name: str
    enabled: bool
    transport: Literal["http", "stdio"]
    url: str
    command: str
    args: list[str]
    cwd: str
    headerKeys: list[str]
    envKeys: list[str]


class McpSnapshotPayload(TypedDict):
    configPath: str
    servers: list[McpServerEntry]


class McpServerSpec(TypedDict, total=False):
    url: str
    headers: dict[str, str]
    command: str
    args: list[str]
    env: dict[str, str]
    cwd: str
    enabled: bool


class SessionJobEntry(TypedDict):
    pid: int | str
    command: str
    label: str
    elapsed_s: float
    sessionId: NotRequired[str]
    sessionTitle: NotRequired[str]


class ProviderDescriptorPayload(TypedDict):
    id: str
    label: str
    ready: bool
    status: str
    models: list[str]
    efforts: list[str]
    modelEfforts: dict[str, list[str]]
    defaultModel: str
    defaultEffort: str | None


class BotWakeupRunPayload(TypedDict, total=False):
    run_id: str
    bot_id: str
    source: str
    sender: str
    trust_level: str
    status: str
    summary: str
    created_at: float
    finished_at: float | None


class BotSnapshotPayload(TypedDict, total=False):
    id: int
    bot_id: str
    spec: dict[str, Any]
    memory_md: str
    reason: str
    actor: str
    created_at: float


class BotApprovalPayload(TypedDict, total=False):
    request_id: str
    bot_id: str
    channel: str
    thread_key: str
    action: str
    status: str
    decision: str | None
    actor: str | None
    expires_at: float
    created_at: float
    resolved_at: float | None


class SerializedBotPayload(TypedDict, total=False):
    id: str
    name: str
    enabled: bool
    identity: dict[str, Any]
    model: dict[str, Any]
    wakeups: dict[str, Any]
    tools: dict[str, Any]
    workspace: dict[str, Any]
    permissions: dict[str, Any]
    created_at: float
    updated_at: float
    secretNames: list[str]
