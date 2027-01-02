"""Host-side background bash() job manager for stateless kernels."""

from __future__ import annotations

import asyncio
import contextlib
import re
import signal
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from quartz.kernel.bash_jobs import MAX_OUTPUT_CHARS, BashHandle, BashResult
from quartz.kernel.detached_jobs import DetachedJobRegistry
from quartz.kernel.detached_watcher import DetachedJobWatchers
from quartz.kernel.helpers._shared import _truncate
from quartz.kernel.types import (
    DEFAULT_BASH_TIMEOUT_S,
    DEFAULT_INLINE_WAIT_S,
    DEFAULT_SPAWN_TIMEOUT_S,
    INLINE_WAIT_UNSET,
    INTERACTIVE_BASH_DEFAULT_TIMEOUT_S,
    INTERACTIVE_BASH_MAX_TIMEOUT_S,
)

__all__ = [
    "DEFAULT_INLINE_WAIT_S",
    "INLINE_WAIT_UNSET",
    "HostBashManager",
    "is_worker_command",
]

_MAX_FINISHED_CACHE = 128
_SESSION_ID_UNSET = object()
_WORKER_CMD_RE = re.compile(r"(?:^|[;&|\s])(?:quartz|\S*python\S*\s+-m\s+quartz)\s+(?:.*\s)?(?:-p|--prompt)(?:\s|=)")


def is_worker_command(command: str) -> bool:
    """Return True when ``command`` invokes a headless ``quartz -p`` subagent worker."""
    return bool(_WORKER_CMD_RE.search(command or ""))


class HostBashManager:
    """Tracks background shell jobs on the host so they outlive stateless one-shot cells."""

    def __init__(
        self,
        *,
        cwd: Path,
        spawn_spec: Callable[[str], tuple[list[str] | None, dict[str, str]]],
        on_bg_update: Callable[[int, list[Any]], None] | None = None,
        on_event: Callable[[dict[str, Any]], None],
        session_id: str | None = None,
        adopt_detached: bool = True,
    ) -> None:
        self._cwd = cwd
        self._spawn_spec = spawn_spec
        self._detached = DetachedJobRegistry(spawn_spec)
        del on_bg_update
        self._on_event = on_event
        self.session_id = session_id
        self._detached_watchers = DetachedJobWatchers(
            self._detached,
            on_event=self._emit_detached_event,
            session_id=session_id,
        )
        self._running: dict[int, BashHandle] = {}
        self._finished: OrderedDict[int, BashHandle] = OrderedDict()
        self._active_cell_ids: set[str] = set()
        self._pending_done_for_cell: dict[str, list[BashHandle]] = {}
        self._blocking_pids: set[int] = set()
        self.headless = False
        self.channel = False
        self.inline_wait_s: float | None = DEFAULT_INLINE_WAIT_S
        # Adopt detached jobs from earlier sessions; errors must never block construction.
        if adopt_detached:
            with contextlib.suppress(Exception):
                self._detached_watchers.adopt()

    def configure(
        self,
        *,
        headless: bool | None = None,
        channel: bool | None = None,
        inline_wait_s: float | object | None = INLINE_WAIT_UNSET,
        session_id: str | object | None = _SESSION_ID_UNSET,
    ) -> None:
        if headless is not None:
            self.headless = bool(headless)
        if channel is not None:
            self.channel = bool(channel)
        if inline_wait_s is not INLINE_WAIT_UNSET:
            self.inline_wait_s = None if inline_wait_s is None else max(0.0, float(cast(float, inline_wait_s)))
        if session_id is not _SESSION_ID_UNSET:
            resolved_session_id = cast(str | None, session_id)
            self.session_id = resolved_session_id
            self._detached_watchers.set_session_id(resolved_session_id)
        with contextlib.suppress(Exception):
            self._detached_watchers.ensure_adopted()

    def begin_cell(self, cell_id: str) -> None:
        with contextlib.suppress(Exception):
            self._detached_watchers.ensure_adopted()
        self._active_cell_ids.add(cell_id)

    def end_cell(self, cell_id: str) -> None:
        self._active_cell_ids.discard(cell_id)
        deferred = self._pending_done_for_cell.pop(cell_id, [])
        if not self.headless:
            for handle in deferred:
                if not handle._awaited:
                    self._emit_done_event(handle)

    def _lookup(self, pid: int) -> BashHandle | None:
        return self._running.get(pid) or self._finished.get(pid)

    def _resolve_job(
        self,
        pid: int,
        *,
        running_only: bool = False,
    ) -> tuple[BashHandle | None, tuple[Path, dict[str, Any]] | None]:
        handle = self._running.get(pid) if running_only else self._lookup(pid)
        if handle is not None:
            return handle, None
        det = self._detached.find(pid, session_id=self.session_id)
        return None, det

    def running_count(self) -> int:
        # Count tracked + detached jobs without materializing full metadata dicts.
        tracked = sum(1 for h in self._running.values() if h.running)
        return tracked + self._detached.running_count(session_id=self.session_id)

    def running_jobs(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        jobs: list[dict[str, Any]] = [
            {
                "pid": h.pid,
                "command": h.command,
                "elapsed_s": max(0.0, now - h._start_time),
                "started_at": h._started_wall,
                "kind": "subagent" if h.is_worker else "bash",
                "status": "running",
                "cwd": h.cwd,
            }
            for h in self._running.values()
            if h.running
        ]
        jobs.extend(self._detached.running_entries(session_id=self.session_id))
        return jobs

    def finished_jobs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return recently finished tracked + detached jobs (newest-first)."""
        out: list[dict[str, Any]] = []
        seen_pids: set[int] = set()
        for h in reversed(self._finished.values()):
            res = h._result
            if res is None:
                continue
            seen_pids.add(h.pid)
            status = "timed_out" if res.timed_out else ("done" if res.exit_code == 0 else "failed")
            out.append(
                {
                    "pid": h.pid,
                    "command": h.command,
                    "elapsed_s": res.duration,
                    "duration": res.duration,
                    "started_at": h._started_wall,
                    "kind": "subagent" if h.is_worker else "bash",
                    "status": status,
                    "exit_code": res.exit_code,
                    "timed_out": res.timed_out,
                    "cwd": h.cwd,
                }
            )
        for entry in self._detached.finished_entries(limit=limit, session_id=self.session_id):
            pid = int(entry.get("pid", 0) or 0)
            if pid and pid not in seen_pids:
                seen_pids.add(pid)
                out.append(entry)
        out.sort(key=lambda item: float(item.get("started_at") or 0.0), reverse=True)
        return out[: max(0, limit)]

    def all_jobs(self, *, finished_limit: int = 20) -> list[dict[str, Any]]:
        """Return running jobs followed by recently finished jobs."""
        running = self.running_jobs()
        running_pids = {str(job.get("pid")) for job in running if job.get("pid") is not None}
        finished = [job for job in self.finished_jobs(limit=finished_limit) if str(job.get("pid")) not in running_pids]
        return [*running, *finished]

    def _emit_done_event(self, handle: BashHandle) -> None:
        if handle._result is None:
            return
        self._on_event(
            {
                "type": "event",
                "event": "bash_done",
                "pid": handle.pid,
                "command": handle.command,
                "exit_code": handle._result.exit_code,
                "duration": handle._result.duration,
                "timed_out": handle._result.timed_out,
                "tail": _truncate(handle.tail(30), 4000, full_path=str(handle.output_path)),
            }
        )

    def _emit_detached_event(self, event: dict[str, Any]) -> None:
        """Relay a detached watcher event."""
        self._on_event(event)

    # Public alias used by tests/callers that need adoption after restart.
    def adopt_detached_jobs(self) -> None:
        self._detached_watchers.adopt()

    def _on_bash_done(self, handle: BashHandle) -> None:
        self._running.pop(handle.pid, None)
        self._finished[handle.pid] = handle
        self._finished.move_to_end(handle.pid)
        while len(self._finished) > _MAX_FINISHED_CACHE:
            self._finished.popitem(last=False)
        if handle._awaited:
            return
        cid = handle._started_cell_id
        if cid is not None and cid in self._active_cell_ids:
            self._pending_done_for_cell.setdefault(cid, []).append(handle)
            return
        self._emit_done_event(handle)

    def _resolve_bash_cwd(self, raw_cwd: str | Path | None) -> Path:
        if not raw_cwd:
            return self._cwd
        try:
            candidate = Path(raw_cwd).resolve()
            if candidate.is_dir():
                return candidate
        except OSError:
            pass
        return self._cwd

    def _resolve_timeout(
        self,
        timeout: float | None,
        *,
        blocking: bool,
        timeout_unset: bool,
    ) -> float | None:
        if blocking:
            if self.headless:
                return DEFAULT_BASH_TIMEOUT_S if timeout_unset else timeout
            if timeout_unset:
                return INTERACTIVE_BASH_DEFAULT_TIMEOUT_S
            if timeout is None or float(timeout) > INTERACTIVE_BASH_MAX_TIMEOUT_S:
                raise ValueError(
                    f"Interactive bash() is capped at {INTERACTIVE_BASH_MAX_TIMEOUT_S:g}s so turns stay responsive. "
                    "For long commands (builds, full test suites, installs, gh run watch, deploys), "
                    "use spawn(cmd, timeout=600) and end your turn — [bash-done] wakes you."
                )
            return float(timeout)
        return DEFAULT_SPAWN_TIMEOUT_S if timeout_unset else timeout

    def start_bash(
        self,
        command: str,
        *,
        timeout: float | None = DEFAULT_BASH_TIMEOUT_S,
        timeout_unset: bool = False,
        blocking: bool = False,
        cell_id: str | None = None,
        cwd: str | Path | None = None,
        is_worker: bool = False,
        extra_env: dict[str, str] | None = None,
        detach: bool | None = False,
    ) -> dict[str, Any]:
        run_cwd = self._resolve_bash_cwd(cwd)
        eff_timeout = self._resolve_timeout(timeout, blocking=blocking, timeout_unset=timeout_unset)
        eff_detach = False if blocking else (self.channel if detach is None else bool(detach))
        if eff_detach:
            info = self._detached.start(
                command,
                timeout=eff_timeout,
                cwd=run_cwd,
                extra_env=extra_env,
                session_id=self.session_id,
            )
            det = self._detached.find(int(info["pid"]), session_id=self.session_id)
            if det is not None:
                self._detached_watchers.watch(det[0], det[1])
            info["timeout"] = eff_timeout
            return info
        worker_flag = is_worker or is_worker_command(command)
        env_updates = dict(extra_env or {})
        argv, env = self._spawn_spec(command)
        if self.session_id:
            env = {**env, "QUARTZ_SESSION_ID": self.session_id}
        if env_updates:
            env = {**env, **env_updates}
        handle = BashHandle(
            command=command,
            timeout=eff_timeout,
            started_cell_id=cell_id,
            on_done_callback=self._on_bash_done,
            argv=argv,
            cwd=run_cwd,
            env=env,
            is_worker=worker_flag,
        )
        self._running[handle.pid] = handle
        if blocking:
            self._blocking_pids.add(handle.pid)
        return {"pid": handle.pid, "command": handle.command, "timeout": eff_timeout}

    async def wait_job(self, pid: int) -> dict[str, Any]:
        handle, det = self._resolve_job(pid)
        if handle is None:
            if det is not None:
                # Caller is awaiting the result itself; suppress the duplicate wake.
                self._detached_watchers.suppress(pid)
                res_dict = await self._detached.wait(det)
                res_dict.setdefault("pid", pid)
                return res_dict
            raise KeyError(f"Unknown bash job pid: {pid}")
        res: BashResult = await handle
        was_blocking = handle.pid in self._blocking_pids
        self._blocking_pids.discard(handle.pid)
        output = res.output
        if was_blocking and res.timed_out and not self.headless:
            secs = f"{handle._timeout:g}s" if handle._timeout is not None else "timeout"
            hint = (
                f"[hint] Interactive bash() timed out after {secs} (foreground stopped). "
                "For long work, use spawn(cmd, timeout=600) and end your turn — [bash-done] wakes you.\n"
            )
            output = f"{output}\n{hint}" if output and not output.endswith("\n") else f"{output}{hint}"
        return {
            "pid": handle.pid,
            "exit_code": res.exit_code,
            "output": output,
            "duration": res.duration,
            "timed_out": res.timed_out,
            "dropped_lines": handle.dropped_lines,
        }

    def poll_job(self, pid: int) -> dict[str, Any]:
        handle, det = self._resolve_job(pid)
        if handle is None:
            if det is None:
                return {"found": False, "running": False, "dropped_lines": 0, "result": None}
            job_dir, meta = det
            res = self._detached.read_result(job_dir)
            if res is None and not self._detached.is_alive(job_dir, meta):
                res = self._detached.read_result(job_dir)
                if res is None:
                    started = float(meta.get("started_at") or time.time())
                    return {
                        "found": True,
                        "running": False,
                        "dropped_lines": 0,
                        "result": {
                            "pid": pid,
                            "exit_code": -1,
                            "output": self._detached.output(job_dir),
                            "duration": max(0.0, time.time() - started),
                            "timed_out": False,
                        },
                    }
            return {
                "found": True,
                "running": res is None,
                "dropped_lines": 0,
                "result": (
                    {
                        "pid": pid,
                        "exit_code": int(res.get("exit_code", -1)),
                        "output": self._detached.output(job_dir),
                        "duration": float(res.get("duration", 0.0)),
                        "timed_out": bool(res.get("timed_out", False)),
                    }
                    if res is not None
                    else None
                ),
            }
        res = handle.poll()
        return {
            "found": True,
            "running": handle.running,
            "dropped_lines": handle.dropped_lines,
            "result": (
                {
                    "pid": handle.pid,
                    "exit_code": res.exit_code,
                    "output": res.output,
                    "duration": res.duration,
                    "timed_out": res.timed_out,
                }
                if res is not None
                else None
            ),
        }

    def tail_job(self, pid: int, lines: int = 50) -> tuple[bool, str]:
        handle, det = self._resolve_job(pid)
        if handle is not None:
            return True, handle.tail(lines)
        if det is not None:
            return True, self._detached.tail(det[0], lines)
        return False, ""

    def output_job(self, pid: int) -> tuple[bool, str]:
        handle, det = self._resolve_job(pid)
        if handle is not None:
            return True, handle.output()
        if det is not None:
            return True, self._detached.output(det[0])
        return False, ""

    def kill_job(self, pid: int, *, sig: int = signal.SIGTERM, grace: float = 5.0) -> bool:
        handle, det = self._resolve_job(pid, running_only=True)
        if handle is not None:
            handle.kill(sig=sig, grace=grace)
            return True
        if det is not None:
            return self._detached.signal(det[0], det[1], sig)
        return False

    async def akill_job(self, pid: int, *, sig: int = signal.SIGTERM, grace: float = 1.5) -> bool:
        handle, det = self._resolve_job(pid, running_only=True)
        if handle is None:
            if det is None:
                return False
            return await self._detached.akill(det, sig=sig, grace=grace)
        handle.kill(sig=sig, grace=grace)
        try:
            await asyncio.wait_for(asyncio.shield(handle._task), timeout=grace + 1.0)
        except TimeoutError:
            handle.kill(sig=signal.SIGKILL, grace=0.0)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(handle._task), timeout=1.0)
        return True

    async def run_cell_jobs_inline(self, cell_id: str) -> str:
        """Await un-awaited jobs started in ``cell_id``, bounded by ``inline_wait_s``.

        The wait exists so a headless run does not lose output when its kernel is torn down.
        It must stay bounded: a command that never exits (a server, a watcher) would otherwise
        hold the cell open forever. On timeout the handle stays running and is handed back to
        the model, which can poll it in a later cell.
        """
        running_mine = [h for h in list(self._running.values()) if h._started_cell_id == cell_id and not h._awaited]
        deferred_mine = [h for h in self._pending_done_for_cell.pop(cell_id, []) if not h._awaited]
        chunks: list[str] = []
        for handle in [*deferred_mine, *running_mine]:
            handle._awaited = True
            res = await self._await_inline(handle, chunks, cell_id=cell_id)
            if res is None:
                continue
            suffix = " · timed out (foreground stopped)" if res.timed_out else ""
            chunks.append(f"[bash] {handle.command}\nexit: {res.exit_code} · {res.duration}s{suffix}\n")
            if res.output:
                shown = _truncate(res.output, MAX_OUTPUT_CHARS, full_path=str(handle.output_path))
                chunks.append(shown if shown.endswith("\n") else shown + "\n")
            if res.timed_out:
                chunks.append(
                    "[hint] Background job timed out (foreground command stopped; background jobs keep running). "
                    "Re-run with spawn(cmd, timeout=<larger>) if it needs longer, or split the work.\n"
                )
        return "".join(chunks)

    async def _await_inline(self, handle: BashHandle, chunks: list[str], *, cell_id: str) -> BashResult | None:
        """Await one inline job within the configured budget; None means it is still running."""
        budget = self.inline_wait_s
        if budget is None:
            return await handle
        if budget <= 0:
            budget = 0.0
        try:
            return await asyncio.wait_for(asyncio.shield(handle), timeout=budget)
        except TimeoutError:
            pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            handle._awaited = False
            chunks.append(f"[bash] {handle.command}\nerror while waiting: {exc}\n")
            return None
        # Timed out: leave the job running and tell the model exactly how to pick it up.
        handle._awaited = False
        elapsed = round(time.monotonic() - handle._start_time, 1)
        chunks.append(
            f"[bash] {handle.command}\n"
            f"status: still running after {budget:g}s of inline waiting "
            f"(pid {handle.pid}, elapsed {elapsed}s) - it was NOT killed.\n"
            f"pick it up in a later cell: wait_job({handle.pid}) to await it, "
            f"job_output({handle.pid}) to read what it has printed so far, "
            f"bash_jobs() to list running jobs.\n"
        )
        return None

    def close_all(self) -> None:
        """Terminate every running background job and clear manager state.

        Detached jobs are not killed; only their watcher tasks are cancelled.
        """
        self._detached_watchers.cancel_all()
        handles = list(self._running.values())
        self._running.clear()
        self._pending_done_for_cell.clear()
        self._active_cell_ids.clear()
        for handle in handles:
            handle._awaited = True
            with contextlib.suppress(Exception):
                handle.kill(sig=signal.SIGKILL, grace=0.0)
            with contextlib.suppress(Exception):
                handle._proc.wait(timeout=0.2)
