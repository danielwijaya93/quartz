"""Typed JSON-RPC frame and payload contracts for the Quartz kernel client/worker."""

from __future__ import annotations

from typing import Any, TypedDict

__all__ = [
    "DEFAULT_BASH_TIMEOUT_S",
    "DEFAULT_CELL_TIMEOUT_S",
    "DEFAULT_INLINE_WAIT_S",
    "DEFAULT_SPAWN_TIMEOUT_S",
    "INLINE_WAIT_UNSET",
    "INTERACTIVE_BASH_DEFAULT_TIMEOUT_S",
    "INTERACTIVE_BASH_MAX_TIMEOUT_S",
    "MAX_TIMEOUT_S",
    "BashJobInfo",
    "HelperListResult",
    "HostRpcParams",
    "HostRpcResult",
    "KernelRpcFrame",
]

DEFAULT_INLINE_WAIT_S = 120.0
DEFAULT_CELL_TIMEOUT_S = 120.0
DEFAULT_BASH_TIMEOUT_S = 120.0
INTERACTIVE_BASH_DEFAULT_TIMEOUT_S = 30.0
INTERACTIVE_BASH_MAX_TIMEOUT_S = 120.0
DEFAULT_SPAWN_TIMEOUT_S = 600.0
MAX_TIMEOUT_S = 3600.0
INLINE_WAIT_UNSET: Any = object()


class BashJobInfo(TypedDict, total=False):
    pid: int | str
    id: str
    command: str
    prompt: str
    schedule: str
    description: str
    runs: int
    max_runs: int | None
    next_run: str
    next_run_at: float | None
    last_run_at: float | None
    elapsed_s: float
    duration: float
    started_at: float
    status: str
    kind: str
    exit_code: int | None
    timed_out: bool
    cwd: str


class HelperListResult(TypedDict):
    helpers: list[dict[str, Any]]
    warnings: list[str]


class HostRpcParams(TypedDict, total=False):
    action: str
    tool: str
    args: list[str]
    cwd: str
    extra_env: dict[str, str]
    server: str
    arguments: dict[str, Any]
    query: str
    limit: int
    command: str
    timeout: float | None
    timeout_unset: bool
    blocking: bool
    cell_id: str | None
    detach: bool | None
    pid: int
    n: int
    sig: int
    grace: float
    prompt_file: str
    session_id: str
    provider: str | None
    model: str | None
    effort: str | None


class HostRpcResult(TypedDict, total=False):
    ok: bool
    error: str
    exit_code: int
    stdout: str
    stderr: str
    result: Any
    servers: list[str]
    tools: list[Any]
    pid: int
    command: str


class KernelRpcFrame(TypedDict, total=False):
    id: str
    type: str
    ok: bool
    code: str
    cwd: str
    headless: bool
    mcp_servers: list[str]
    host_bash: bool
    stdout: str
    stderr: str
    result: str | None
    images: list[dict[str, str]]
    files: list[dict[str, Any]]
    helpers: list[dict[str, Any]]
    warnings: list[str]
    pid: int
    lines: int
    found: bool
    tail: str
    killed: bool
    error: str
    event: str
    kind: str
    count: int
    jobs: list[BashJobInfo]
    params: HostRpcParams
