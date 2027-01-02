"""Host-relayed background bash job operations for the stateless kernel worker."""

from __future__ import annotations

import asyncio
import os
import shlex
import signal
from collections.abc import Mapping, Sequence
from typing import Any

from quartz.kernel.bash_jobs import BashResult, RemoteBashHandle
from quartz.kernel.host_channel import current_cell_id
from quartz.kernel.types import DEFAULT_BASH_TIMEOUT_S

__all__ = ["JobOps"]


def _coerce_command(command: str | Sequence[str]) -> str:
    if isinstance(command, str):
        return command
    return shlex.join(str(part) for part in command)


class JobOps:
    """Job start/poll/kill/wait operations relayed to the host ``HostBashManager``."""

    def __init__(self, *, channel: Any) -> None:
        self._channel = channel

    def start_bash(
        self,
        command: str | Sequence[str],
        cwd: str | os.PathLike[str] | None = None,
        timeout: float | None = DEFAULT_BASH_TIMEOUT_S,
        env: Mapping[str, str] | None = None,
        detach: bool = False,
    ) -> RemoteBashHandle:
        cmd_str = _coerce_command(command)
        target_cwd = os.fspath(cwd) if cwd is not None else os.getcwd()
        if cwd is not None and not os.path.isdir(target_cwd):
            raise FileNotFoundError(f"Working directory does not exist: {target_cwd}")
        params: dict[str, Any] = {
            "command": cmd_str,
            "timeout": timeout,
            "cell_id": current_cell_id(),
            "cwd": target_cwd,
        }
        if env:
            params["extra_env"] = {str(k): str(v) for k, v in env.items()}
        if detach:
            params["detach"] = True
        info = self._channel.rpc_sync("bash.start", params, 30.0)
        return RemoteBashHandle(
            pid=int(info["pid"]),
            command=str(info.get("command", cmd_str)),
            rpc_sync=self._channel.rpc_sync,
            rpc_async=self._channel.rpc,
        )

    def run_bash(
        self,
        command: str | Sequence[str],
        cwd: str | os.PathLike[str] | None = None,
        timeout: float | None = DEFAULT_BASH_TIMEOUT_S,
        env: Mapping[str, str] | None = None,
    ) -> BashResult:
        """Blocking shell command returning ``BashResult`` directly (no ``await``)."""
        handle = self.start_bash(command, cwd=cwd, timeout=timeout, env=env, detach=False)
        wait_timeout = (float(timeout) + 30.0) if timeout is not None else None
        res = self._channel.rpc_sync("bash.wait", {"pid": handle.pid}, wait_timeout)
        return BashResult(
            exit_code=int(res.get("exit_code", -1)),
            output=str(res.get("output", "")),
            duration=float(res.get("duration", 0.0)),
            timed_out=bool(res.get("timed_out", False)),
            pid=handle.pid,
        )

    def bash_jobs(self) -> list[dict[str, Any]]:
        resp = self._channel.rpc_sync("bash.jobs", {}, 15.0)
        jobs = resp.get("jobs") if isinstance(resp, dict) else None
        return list(jobs) if isinstance(jobs, list) else []

    def job_output(self, pid: int) -> str:
        """Output of a job by pid, running or finished. Pairs with a bounded inline wait."""
        resp = self._channel.rpc_sync("bash.output", {"pid": int(pid)}, 15.0)
        found = bool(resp.get("found")) if isinstance(resp, dict) else False
        return str(resp.get("output", "")) if found else ""

    async def wait_job(self, pid: int, timeout: float | None = None) -> BashResult:
        """Await a job by pid from any later cell; survives stateless cell boundaries."""
        target = int(pid)
        res = await asyncio.wait_for(
            self._channel.rpc("bash.wait", {"pid": target}, timeout),
            timeout=timeout,
        )
        return BashResult(
            exit_code=int(res.get("exit_code", -1)),
            output=str(res.get("output", "")),
            duration=float(res.get("duration", 0.0)),
            timed_out=bool(res.get("timed_out", False)),
            pid=target,
        )

    def kill_job(self, pid: int, sig: int = signal.SIGTERM, grace: float = 5.0) -> bool:
        resp = self._channel.rpc_sync(
            "bash.kill",
            {"pid": int(pid), "sig": int(sig), "grace": float(grace)},
            15.0,
        )
        return bool(resp.get("killed", False)) if isinstance(resp, dict) else False
