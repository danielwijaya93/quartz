"""Host-relayed background bash job operations for the stateless kernel worker."""

from __future__ import annotations

import asyncio
import os
import signal
from typing import Any

from quartz.kernel.bash_jobs import BashResult, RemoteBashHandle
from quartz.kernel.host_channel import current_cell_id
from quartz.kernel.types import DEFAULT_BASH_TIMEOUT_S

__all__ = ["JobOps"]


class JobOps:
    """Job start/poll/kill/wait operations relayed to the host ``HostBashManager``."""

    def __init__(self, *, channel: Any) -> None:
        self._channel = channel

    def start_bash(
        self,
        command: str,
        timeout: float | None = DEFAULT_BASH_TIMEOUT_S,
        detach: bool = False,
        check_every: float | None = None,
    ) -> RemoteBashHandle:
        params: dict[str, Any] = {
            "command": command,
            "timeout": timeout,
            "cell_id": current_cell_id(),
            "cwd": os.getcwd(),
        }
        if detach:
            params["detach"] = True
        if check_every is not None:
            params["check_every"] = check_every
        info = self._channel.rpc_sync("bash.start", params, 30.0)
        return RemoteBashHandle(
            pid=int(info["pid"]),
            command=str(info.get("command", command)),
            rpc_sync=self._channel.rpc_sync,
            rpc_async=self._channel.rpc,
        )

    def launch_worker(
        self,
        prompt_file: str,
        cwd: str,
        session_id: str,
        timeout: float | None = 600,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        *,
        headless: bool = False,
    ) -> RemoteBashHandle:
        del headless
        info = self._channel.rpc_sync(
            "bash.launch_worker",
            {
                "prompt_file": prompt_file,
                "cwd": cwd,
                "session_id": session_id,
                "timeout": timeout,
                "provider": provider,
                "model": model,
                "effort": effort,
                "cell_id": current_cell_id(),
            },
            30.0,
        )
        return RemoteBashHandle(
            pid=int(info["pid"]),
            command=str(info.get("command", "")),
            rpc_sync=self._channel.rpc_sync,
            rpc_async=self._channel.rpc,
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
        info = self._channel.rpc_sync("bash.poll", {"pid": target}, 15.0)
        if not (isinstance(info, dict) and info.get("found")):
            raise KeyError(f"Unknown bash job pid: {target}")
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
