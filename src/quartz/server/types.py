"""Typed API payload and internal event contracts for `quartz serve`."""

from __future__ import annotations

from typing import Literal, TypedDict

TerminalStatus = Literal["idle", "working", "done", "error"]
ReplayMode = Literal["delta", "full"]


class ErrorPayload(TypedDict):
    error: str


class OkPayload(TypedDict):
    ok: bool


class HealthPayload(TypedDict):
    ok: bool
    version: str
    auth_required: bool


class AuthStatusPayload(TypedDict):
    ok: bool
    auth_required: bool


class AuthErrorPayload(TypedDict):
    ok: bool
    error: str


class ServerInfoPayload(TypedDict):
    version: str
    hostname: str
    default_cwd: str
    home: str
    auth_required: bool


class UploadedFilePayload(TypedDict):
    name: str
    rel_path: str
    size: int
    mime_type: str
    is_image: bool
    is_html: bool
    download_url: str
    preview_url: str | None


class UploadResponsePayload(TypedDict):
    files: list[UploadedFilePayload]


class WorkspaceFileEntry(TypedDict):
    name: str
    rel_path: str
    is_dir: bool
    size: int
    mtime: float
    mime_type: str
    is_image: bool
    is_html: bool
    download_url: str | None
    preview_url: str | None


class WorkspaceFilesListing(TypedDict):
    path: str
    parent: str | None
    entries: list[WorkspaceFileEntry]


class DirectoryItem(TypedDict):
    name: str
    path: str


class RecentWorkspacesPayload(TypedDict):
    workspaces: list[DirectoryItem]


class DirectoryBrowseListing(TypedDict):
    path: str
    parent: str | None
    dirs: list[DirectoryItem]


class TerminalStatusPayload(TypedDict):
    term_id: str
    cwd: str
    session_id: str | None
    title: str | None
    status: TerminalStatus
    status_message: str | None
    status_updated_at: float
    in_inbox: bool
    alive: bool
    exit_code: int | None


class TerminalSummaryPayload(TerminalStatusPayload):
    cols: int
    rows: int
    created_at: float
    last_activity: float


class TerminalListPayload(TypedDict):
    terminals: list[TerminalSummaryPayload]


class TerminalCreatePayload(TypedDict):
    term_id: str
    cwd: str
    cols: int
    rows: int
    alive: bool


class TerminalKillPayload(TypedDict):
    killed: bool


class TerminalConnectedPayload(TypedDict):
    term_id: str
    cwd: str
    session_id: str | None
    title: str | None
    status: TerminalStatus
    status_message: str | None
    status_updated_at: float
    in_inbox: bool
    alive: bool
    seq: int
    replay_mode: ReplayMode
    replay_b64: str


class TerminalOutputPayload(TypedDict):
    b64: str
    seq: int


class TerminalExitPayload(TypedDict):
    exit_code: int | None


class NotificationPayload(TypedDict):
    term_id: str
    title: str
    body: str
    cwd: str
    mode: Literal["terminal"]


class ArtifactPayload(TypedDict):
    name: str
    rel_path: str
    size: int
    mime_type: str
    is_image: bool
    is_html: bool
    is_svg: bool
    created_at: float
    download_url: str
    preview_url: str | None


class PreviewLinkPayload(TypedDict):
    url: str
    expires_at: float
    scope: Literal["file", "dir"]


class ArtifactListPayload(TypedDict):
    artifacts: list[ArtifactPayload]


TerminalSSEPayload = (
    TerminalConnectedPayload | TerminalOutputPayload | TerminalExitPayload | ArtifactPayload | ErrorPayload
)
TerminalSSEFrame = tuple[str, TerminalSSEPayload, str | None]
