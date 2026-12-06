"""Typed internal route and session payloads for `quartz web`."""

from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

__all__ = [
    "ActiveSessionEntry",
    "ActiveSessionWireItem",
    "McpServerEntry",
    "McpServerSpec",
    "McpSnapshotPayload",
    "ProviderDescriptorPayload",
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
    watcherProvider: str
    watcherModel: str
    watcherAntistallDefault: bool
    watcherDelaySeconds: int
    watcherDefaultMaxTurns: int
    watcherAntistallMaxNudges: int
    watcherDefaultPrompt: str
    autoRenameEnabled: bool
    sttModel: str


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
    kind: NotRequired[str]
    steerable: NotRequired[bool]
    steerCount: NotRequired[int]
    lastSteer: NotRequired[str | None]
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


