"""Go↔Python Unix-socket RPC client for Code Mode cells.

Provides bash (sync + background/detach), job management, cron scheduling,
MCP tool proxy (`mcp.<server>.<tool>(...)` / `mcp["name"].tool(...)`), and
todo updates using only Python stdlib (zero third-party dependencies).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import time
from typing import Any


def _rpc(method: str, params: dict[str, Any] | None = None) -> Any:
    sock_path = os.environ.get("QUARTZ_BRIDGE_SOCK", "").strip()
    if not sock_path:
        raise RuntimeError(f"Quartz bridge socket not available for {method!r}")
    payload = json.dumps({"method": method, "params": params or {}}) + "\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(sock_path)
        s.sendall(payload.encode("utf-8"))
        buf = bytearray()
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
    raw = buf.decode("utf-8", errors="replace").strip()
    if not raw:
        raise RuntimeError(f"Empty RPC response for {method!r}")
    resp = json.loads(raw.splitlines()[0])
    if not resp.get("ok"):
        raise RuntimeError(resp.get("error") or f"RPC {method!r} failed")
    return resp.get("result")


class BashResult:
    """Result of a synchronous bash() command."""

    def __init__(
        self,
        *,
        stdout: str = "",
        stderr: str = "",
        returncode: int = 0,
        timed_out: bool = False,
        duration: float = 0.0,
    ) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = int(returncode)
        self.exit_code = self.returncode
        self.ok = self.returncode == 0 and not timed_out
        self.timed_out = bool(timed_out)
        self.duration = float(duration)

    @property
    def output(self) -> str:
        if self.stdout and self.stderr:
            return self.stdout.rstrip("\n") + "\n" + self.stderr
        return self.stdout or self.stderr

    def __str__(self) -> str:
        parts: list[str] = []
        if self.stdout:
            parts.append(self.stdout.rstrip("\n"))
        if self.stderr:
            parts.append("[stderr]\n" + self.stderr.rstrip("\n"))
        if self.timed_out:
            parts.append(f"[timed out after {self.duration:.1f}s]")
        if not parts:
            return "(ok, no output)" if self.ok else f"(exit code {self.returncode}, no output)"
        if self.returncode != 0 and not self.timed_out:
            parts.append(f"[exit code {self.returncode}]")
        return "\n".join(parts)

    def __repr__(self) -> str:
        return str(self)


class BashHandle:
    """Handle for a background/detached bash job managed by the Go harness."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.id = str(data.get("id", ""))
        self.pid = int(data.get("pid", 0))
        self.status = str(data.get("status", "running"))
        self.command = str(data.get("command", ""))

    def output(self) -> str:
        return job_output(self.id)

    def wait(self, timeout: float | None = None) -> dict[str, Any]:
        return wait_job(self.id, timeout=timeout)

    def kill(self) -> str:
        return kill_job(self.id)

    def __str__(self) -> str:
        return f"BashHandle(id={self.id!r}, pid={self.pid}, status={self.status!r}) — harness will send [bash-done] when finished"

    def __repr__(self) -> str:
        return str(self)


def bash(
    command: str,
    *,
    timeout: float = 120.0,
    cwd: str | None = None,
    background: bool = False,
    detach: bool = False,
) -> BashResult | BashHandle:
    """Execute a bash command synchronously or in the background."""
    if os.environ.get("QUARTZ_BRIDGE_SOCK"):
        res = _rpc(
            "bash",
            {
                "command": command,
                "timeout": float(timeout),
                "cwd": cwd or os.getcwd(),
                "background": bool(background),
                "detach": bool(detach),
            },
        )
        if res.get("background"):
            return BashHandle(res)
        return BashResult(
            stdout=res.get("stdout", ""),
            stderr=res.get("stderr", ""),
            returncode=int(res.get("exit_code", 0)),
            timed_out=bool(res.get("timed_out", False)),
            duration=float(res.get("duration", 0.0)),
        )

    if background or detach:
        raise RuntimeError("background/detach bash requires active Quartz bridge")

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            ["bash", "-lc", command],
            cwd=cwd or os.getcwd(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return BashResult(
            stdout=proc.stdout,
            stderr=proc.stderr,
            returncode=proc.returncode,
            duration=time.monotonic() - t0,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return BashResult(
            stdout=out,
            stderr=err,
            returncode=124,
            timed_out=True,
            duration=time.monotonic() - t0,
        )


def bash_jobs() -> list[dict[str, Any]]:
    """List running and recently finished background bash jobs."""
    return list(_rpc("bash_jobs") or [])


def jobs() -> list[dict[str, Any]]:
    """Alias for bash_jobs()."""
    return bash_jobs()


def job_output(job_id: str) -> str:
    """Read captured tail output of a background bash job."""
    res = _rpc("job_output", {"id": str(job_id)})
    return str((res or {}).get("tail", ""))


def wait_job(job_id: str, timeout: float | None = None) -> dict[str, Any]:
    """Block until a background bash job completes (prefer letting [bash-done] wake you)."""
    params: dict[str, Any] = {"id": str(job_id)}
    if timeout is not None:
        params["timeout"] = float(timeout)
    return dict(_rpc("wait_job", params) or {})


def kill_job(job_id: str) -> str:
    """Terminate a running background bash job by ID."""
    return str(_rpc("kill_job", {"id": str(job_id)}))


def cron(
    schedule: str,
    prompt: str = "",
    *,
    max_runs: int = 0,
    once: bool = False,
) -> dict[str, Any]:
    """Register a non-blocking timer or recurring cron schedule (`[cron ...]` wake)."""
    return dict(
        _rpc(
            "cron",
            {
                "schedule": str(schedule),
                "prompt": str(prompt),
                "max_runs": int(max_runs),
                "once": bool(once),
            },
        )
        or {}
    )


def cron_list() -> list[dict[str, Any]]:
    """List active cron/timer schedules."""
    return list(_rpc("cron_list") or [])


def cron_cancel(cron_id: str) -> str:
    """Cancel an active cron/timer schedule by ID."""
    return str(_rpc("cron_cancel", {"id": str(cron_id)}))


def bridge_update_todo(todos: list[dict[str, Any]]) -> str:
    """Send todo list update through the Go bridge."""
    return str(_rpc("update_todo", {"todos": todos}))


class _MCPServerProxy:
    def __init__(self, server: str) -> None:
        self._server = server

    def __getattr__(self, tool: str) -> Any:
        if tool.startswith("_"):
            raise AttributeError(tool)

        async def _call(**kwargs: Any) -> Any:
            res = await asyncio.to_thread(
                _rpc,
                "mcp_call",
                {"server": self._server, "tool": tool, "arguments": kwargs},
            )
            text = (res or {}).get("text", "")
            if (res or {}).get("is_error"):
                raise RuntimeError(text or f"MCP {self._server}.{tool} returned error")
            if isinstance(text, str):
                s = text.strip()
                if s.startswith("{") or s.startswith("["):
                    try:
                        return json.loads(s)
                    except Exception:
                        pass
            return text

        _call.__name__ = tool
        return _call

    def __getitem__(self, tool: str) -> Any:
        return self.__getattr__(tool)


class _MCPProxy:
    """Dynamic proxy for Go-managed MCP servers (`mcp.server.tool(...)` or `mcp['cua-driver'].click(...)`)."""

    def __getattr__(self, server: str) -> _MCPServerProxy:
        if server.startswith("_"):
            raise AttributeError(server)
        return _MCPServerProxy(server)

    def __getitem__(self, server: str) -> _MCPServerProxy:
        return _MCPServerProxy(server)

    async def list_tools(self) -> list[dict[str, Any]]:
        return list(await asyncio.to_thread(_rpc, "mcp_list") or [])


mcp = _MCPProxy()
