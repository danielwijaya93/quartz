"""Background bash job operations for the stateless kernel worker.

Everything about the jobs a cell can start and inspect: starting local and
host-relayed bash commands, launching background Quartz workers, awaiting
and killing jobs, and the inline-wait that drains a cell's own jobs before
the cell result is sent. Execution semantics (eval, namespaces) live in
`exec_cell`.
"""

from __future__ import annotations

import asyncio
import io
import os
import signal
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quartz.kernel.bash_jobs import BashHandle, BashResult, RemoteBashHandle
from quartz.kernel.helpers import _truncate
from quartz.kernel.host_bash import build_launch_worker_command
from quartz.kernel.host_channel import current_cell_id

__all__ = ["JobOps"]


class JobOps:
    """Job start/poll/kill/wait operations for one worker process."""

    def __init__(
        self,
        *,
        channel: Any,
        host_bash: bool,
        base_cwd: Path,
        active_cell_ids: set[str],
        handles: list[BashHandle],
        send: Callable[[dict[str, Any]], None],
    ) -> None:
        # `active_cell_ids` and `handles` are the worker's own collections, shared
        # by reference: jobs complete on a background thread and the worker, the
        # namespace bindings and `inprocess._kill_handles` all read that same list.
        self._channel = channel
        self._host_bash = host_bash
        self._base_cwd = base_cwd
        self._active_cell_ids = active_cell_ids
        self._handles = handles
        self._send = send

    @property
    def running_count(self) -> int:
        return sum(1 for h in self._handles if h.running)

    def start_bash(self, command: str, timeout: float | None = 600) -> BashHandle | RemoteBashHandle:
        if self._host_bash:
            info = self._channel.rpc_sync(
                "bash.start",
                {
                    "command": command,
                    "timeout": timeout,
                    "cell_id": current_cell_id(),
                    "cwd": os.getcwd(),
                },
                30.0,
            )
            return RemoteBashHandle(
                pid=int(info["pid"]),
                command=str(info.get("command", command)),
                rpc_sync=self._channel.rpc_sync,
                rpc_async=self._channel.rpc,
            )
        handle = BashHandle(
            command=command,
            timeout=timeout,
            started_cell_id=current_cell_id(),
            on_done_callback=self._on_bash_done,
            cwd=os.getcwd(),
        )
        self._handles.append(handle)
        self.send_bg_count()
        return handle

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
    ) -> BashHandle | RemoteBashHandle:
        if self._host_bash:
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
        if headless:
            raise RuntimeError(
                "launch_worker is not available in `-p` (headless) mode: a background "
                "worker needs an interactive session to report back to. Run the command "
                "inline with bash() instead."
            )
        command = build_launch_worker_command(
            prompt_file,
            cwd,
            session_id,
            provider=provider,
            model=model,
            effort=effort,
        )
        return self.start_bash(command, timeout)

    def local_running_jobs(self) -> list[dict[str, Any]]:
        return [
            {
                "pid": h.pid,
                "command": h.command,
                "elapsed_s": max(0.0, time.monotonic() - h._start_time),
                "started_at": h._started_wall,
            }
            for h in self._handles
            if h.running
        ]

    def bash_jobs(self) -> list[dict[str, Any]]:
        if self._host_bash:
            resp = self._channel.rpc_sync("bash.jobs", {}, 15.0)
            jobs = resp.get("jobs") if isinstance(resp, dict) else None
            return list(jobs) if isinstance(jobs, list) else []
        return self.local_running_jobs()

    def job_output(self, pid: int) -> str:
        """Output of a job by pid, running or finished. Pairs with a bounded inline wait."""
        target = int(pid)
        if self._host_bash:
            resp = self._channel.rpc_sync("bash.output", {"pid": target}, 15.0)
            found = bool(resp.get("found")) if isinstance(resp, dict) else False
            return str(resp.get("output", "")) if found else ""
        for h in self._handles:
            if h.pid == target:
                return h.output()
        return ""

    async def wait_job(self, pid: int, timeout: float | None = None) -> BashResult:
        """Await a job by pid from any later cell; survives stateless cell boundaries."""
        target = int(pid)
        if self._host_bash:
            info = self._channel.rpc_sync("bash.poll", {"pid": target}, 15.0)
            if not (isinstance(info, dict) and info.get("found")):
                raise KeyError(f"Unknown bash job pid: {target}")
            res = await asyncio.wait_for(
                self._channel.rpc(
                    "bash.wait", {"pid": target}, None if timeout is None else timeout + 30
                ),
                timeout=None if timeout is None else timeout + 30,
            )
            return BashResult(
                exit_code=int(res.get("exit_code", -1)),
                output=str(res.get("output", "")),
                duration=float(res.get("duration", 0.0)),
                timed_out=bool(res.get("timed_out", False)),
                pid=target,
            )
        for h in self._handles:
            if h.pid == target:
                return await asyncio.wait_for(asyncio.shield(h), timeout=timeout)
        raise KeyError(f"Unknown bash job pid: {target}")

    def kill_job(self, pid: int, sig: int = signal.SIGTERM, grace: float = 5.0) -> bool:
        target_pid = int(pid)
        if self._host_bash:
            resp = self._channel.rpc_sync(
                "bash.kill",
                {"pid": target_pid, "sig": int(sig), "grace": float(grace)},
                15.0,
            )
            return bool(resp.get("killed", False)) if isinstance(resp, dict) else False
        for h in self._handles:
            if h.pid == target_pid and h.running:
                h.kill(sig=sig, grace=grace)
                return True
        return False

    def send_bg_count(self) -> None:
        jobs = self.local_running_jobs()
        self._send({"type": "bg_count", "count": len(jobs)})
        self._send({"type": "bg_jobs", "jobs": jobs})

    def _should_emit_bash_event(self, handle: BashHandle) -> bool:
        return not handle._awaited and (
            handle._started_cell_id is None or handle._started_cell_id not in self._active_cell_ids
        )

    def _on_bash_done(self, handle: BashHandle) -> None:
        import contextlib

        with contextlib.suppress(ValueError):
            self._handles.remove(handle)
        self.send_bg_count()
        if not self._should_emit_bash_event(handle) or handle._result is None:
            return
        self._send(
            {
                "type": "event",
                "event": "bash_done",
                "pid": handle.pid,
                "command": handle.command,
                "exit_code": handle._result.exit_code,
                "duration": handle._result.duration,
                "timed_out": handle._result.timed_out,
                "tail": _truncate(handle.tail(30), 4000),
            }
        )

    async def run_cell_jobs_inline(
        self, cell_id: str, stdout_buf: io.StringIO, inline_wait_s: float | None
    ) -> None:
        """Await un-awaited jobs from this cell, bounded by ``inline_wait_s``.

        Bounded for the same reason as the host twin: a command that never exits must not
        hold the cell open forever. A job that outlives the budget stays running for a later cell.
        """
        mine = [h for h in self._handles if h._started_cell_id == cell_id and h.running]
        budget = inline_wait_s
        for handle in mine:
            handle._awaited = True
            if budget is None:
                result = await handle
            else:
                try:
                    result = await asyncio.wait_for(asyncio.shield(handle), timeout=max(0.0, budget))
                except TimeoutError:
                    handle._awaited = False
                    elapsed = round(time.monotonic() - handle._start_time, 1)
                    stdout_buf.write(
                        f"[bash] {handle.command}\n"
                        f"status: still running after {budget:g}s of inline waiting "
                        f"(pid {handle.pid}, elapsed {elapsed}s) - it was NOT killed.\n"
                        f"pick it up in a later cell: wait_job({handle.pid}) to await it, "
                        f"job_output({handle.pid}) to read what it has printed so far, "
                        f"bash_jobs() to list running jobs.\n"
                    )
                    continue
            suffix = " · timed out" if result.timed_out else ""
            stdout_buf.write(
                f"[bash] {handle.command}\nexit: {result.exit_code} · {result.duration}s{suffix}\n"
            )
            if result.output:
                stdout_buf.write(result.output)
                if not result.output.endswith("\n"):
                    stdout_buf.write("\n")
