"""Host-side background bash() and launch_worker() job manager for stateless kernels."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shlex
import signal
import sys
import tempfile
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quartz.kernel.base import STATUS_TAIL_LINES
from quartz.kernel.bash_jobs import BashHandle, BashResult
from quartz.kernel.helpers import _truncate

__all__ = ["HostBashManager", "build_launch_worker_command", "is_worker_command"]

_MAX_FINISHED_CACHE = 128
DEFAULT_INLINE_WAIT_S = 120.0
INLINE_WAIT_UNSET: Any = object()
_WORKER_CMD_RE = re.compile(r"(?:^|[;&|\s])(?:quartz|\S*python\S*\s+-m\s+quartz)\s+(?:.*\s)?(?:-p|--prompt)(?:\s|=)")


def is_worker_command(command: str) -> bool:
    """Return True when ``command`` invokes a headless ``quartz -p`` subagent worker."""
    return bool(_WORKER_CMD_RE.search(command or ""))


def _create_steer_file(
    scratch_tmp_dir: Path | None,
    *,
    use_sandbox_tmp: bool,
) -> tuple[Path, str]:
    """Create a private append-only JSONL inbox file and return ``(host_path, child_path)``."""
    fname = f"quartz-steer-{uuid.uuid4().hex[:12]}.jsonl"
    if use_sandbox_tmp and scratch_tmp_dir is not None:
        scratch_tmp_dir.mkdir(parents=True, exist_ok=True)
        host_path = scratch_tmp_dir / fname
        child_path = f"/tmp/{fname}"
    else:
        steer_dir = Path(tempfile.gettempdir()) / "quartz-steer"
        steer_dir.mkdir(parents=True, exist_ok=True)
        host_path = steer_dir / fname
        child_path = str(host_path)
    fd = os.open(host_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.close(fd)
    return host_path, child_path


def build_launch_worker_command(
    prompt_file: str,
    cwd: str,
    session_id: str,
    *,
    use_quartz_shim: bool,
    provider: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    sandbox_off: bool = False,
    steer_file: str | None = None,
) -> str:
    """Build the shell command for launching a forked Quartz worker."""
    if not session_id:
        raise ValueError("launch_worker requires a session_id (pass Session.latest_id())")
    prompt_path = shlex.quote(str(prompt_file))
    cwd_path = shlex.quote(str(cwd))
    sid = shlex.quote(str(session_id))
    if use_quartz_shim:
        command = f'quartz -p "$(cat {prompt_path})" -r {sid} --fork --cwd {cwd_path}'
    else:
        py_exe = shlex.quote(sys.executable)
        command = f'{py_exe} -m quartz -p "$(cat {prompt_path})" -r {sid} --fork --cwd {cwd_path}'
    if provider:
        command += f" --provider {shlex.quote(str(provider))}"
    if model:
        command += f" --model {shlex.quote(str(model))}"
    if effort:
        command += f" --effort {shlex.quote(str(effort))}"
    if sandbox_off:
        command += " --sandbox-off"
    if steer_file:
        command += f" --steer-file {shlex.quote(str(steer_file))}"
    return command


class HostBashManager:
    """Tracks background shell jobs on the host so they outlive stateless one-shot cells.

    Each spawned job uses the exact same sandbox and host-bridge environment as the
    session's cells so OS sandboxing remains fail-closed for background commands.
    """

    def __init__(
        self,
        *,
        cwd: Path,
        spawn_spec: Callable[[str], tuple[list[str] | None, dict[str, str], tuple[int, int] | None]],
        on_bg_update: Callable[[int, list[Any]], None],
        on_event: Callable[[dict[str, Any]], None],
        bridge_enabled: Callable[[], bool],
        scratch_tmp_dir: Callable[[], Path | None] | None = None,
    ) -> None:
        self._cwd = cwd
        self._spawn_spec = spawn_spec
        self._on_bg_update = on_bg_update
        self._on_event = on_event
        self._bridge_enabled = bridge_enabled
        self._scratch_tmp_dir = scratch_tmp_dir
        self._running: dict[int, BashHandle] = {}
        self._finished: OrderedDict[int, BashHandle] = OrderedDict()
        self._active_cell_ids: set[str] = set()
        self._pending_done_for_cell: dict[str, list[BashHandle]] = {}
        self.headless = False
        self.background_check_every = 0.0
        self.inline_wait_s: float | None = DEFAULT_INLINE_WAIT_S

    def configure(
        self,
        *,
        headless: bool | None = None,
        background_check_every: float | None = None,
        inline_wait_s: float | object | None = INLINE_WAIT_UNSET,
    ) -> None:
        if headless is not None:
            self.headless = bool(headless)
        if background_check_every is not None:
            self.background_check_every = max(0.0, float(background_check_every))
        if inline_wait_s is not INLINE_WAIT_UNSET:
            self.inline_wait_s = None if inline_wait_s is None else max(0.0, float(inline_wait_s))  # type: ignore[arg-type]

    def begin_cell(self, cell_id: str) -> None:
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

    def _notify_bg_state(self) -> None:
        jobs = self.running_jobs()
        self._on_bg_update(len(jobs), jobs)

    def running_count(self) -> int:
        return sum(1 for h in self._running.values() if h.running)

    def running_jobs(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        return [
            {
                "pid": h.pid,
                "command": h.command,
                "elapsed_s": max(0.0, now - h._start_time),
                "started_at": h._started_wall,
                "kind": "subagent" if h.is_worker else "bash",
                "steerable": h.steer_file is not None,
                "steerCount": len(h.steer_history),
                "lastSteer": h.steer_history[-1]["text"] if h.steer_history else None,
            }
            for h in self._running.values()
            if h.running
        ]

    def steer_job(self, pid: int, text: str) -> dict[str, Any]:
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Steering message cannot be empty")
        handle = self._running.get(pid)
        if handle is None or not handle.running:
            raise KeyError(f"Job {pid} is not running")
        if handle.steer_file is None:
            raise ValueError(f"Job {pid} does not support mid-run steering")
        ts = time.time()
        payload = json.dumps({"text": cleaned, "ts": ts}, ensure_ascii=False) + "\n"
        with handle.steer_file.open("a", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
        handle.steer_history.append({"text": cleaned, "ts": ts})
        self._notify_bg_state()
        return {
            "pid": pid,
            "queued": True,
            "text": cleaned,
            "steerCount": len(handle.steer_history),
        }

    def _should_emit_event(self, handle: BashHandle) -> bool:
        return not handle._awaited and (
            handle._started_cell_id is None
            or handle._started_cell_id not in self._active_cell_ids
        )

    def _on_bash_status(self, handle: BashHandle) -> None:
        if not self._should_emit_event(handle):
            return
        self._on_event(
            {
                "type": "event",
                "event": "bash_status",
                "pid": handle.pid,
                "command": handle.command,
                "elapsed_s": round(handle.elapsed_s, 1),
                "tail": _truncate(handle.tail(STATUS_TAIL_LINES), 2000),
            }
        )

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
                "tail": _truncate(handle.tail(30), 4000),
            }
        )

    def _on_bash_done(self, handle: BashHandle) -> None:
        self._running.pop(handle.pid, None)
        self._finished[handle.pid] = handle
        self._finished.move_to_end(handle.pid)
        while len(self._finished) > _MAX_FINISHED_CACHE:
            self._finished.popitem(last=False)
        self._notify_bg_state()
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

    def start_bash(
        self,
        command: str,
        *,
        timeout: float | None = 600.0,
        cell_id: str | None = None,
        cwd: str | Path | None = None,
        is_worker: bool = False,
        steer_file: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        run_cwd = self._resolve_bash_cwd(cwd)
        worker_flag = is_worker or is_worker_command(command)
        host_steer = steer_file
        env_updates = dict(extra_env or {})
        if worker_flag and host_steer is None:
            scratch_dir = self._scratch_tmp_dir() if self._scratch_tmp_dir is not None else None
            use_sandbox_tmp = scratch_dir is not None and not self._bridge_enabled()
            host_steer, child_steer = _create_steer_file(
                scratch_dir,
                use_sandbox_tmp=use_sandbox_tmp,
            )
            env_updates.setdefault("QUARTZ_STEER_FILE", child_steer)
        argv, env, info_fds = self._spawn_spec(command)
        if env_updates:
            env = {**env, **env_updates}
        handle = BashHandle(
            command=command,
            timeout=timeout,
            started_cell_id=cell_id,
            on_done_callback=self._on_bash_done,
            check_every=self.background_check_every,
            on_status_callback=self._on_bash_status,
            argv=argv,
            cwd=run_cwd,
            env=env,
            bwrap_info_fds=info_fds,
            is_worker=worker_flag,
            steer_file=host_steer,
        )
        self._running[handle.pid] = handle
        self._notify_bg_state()
        return {"pid": handle.pid, "command": handle.command}

    def start_launch_worker(
        self,
        *,
        prompt_file: str,
        cwd: str,
        session_id: str,
        timeout: float | None = 600.0,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        sandbox_off: bool = False,
        cell_id: str | None = None,
    ) -> dict[str, Any]:
        if self.headless:
            raise RuntimeError(
                "launch_worker is not available in `-p` (headless) mode: a background "
                "worker needs an interactive session to report back to. Run the command "
                "inline with bash() instead."
            )
        use_shim = self._bridge_enabled()
        scratch_dir = self._scratch_tmp_dir() if self._scratch_tmp_dir is not None else None
        host_steer, child_steer = _create_steer_file(
            scratch_dir,
            use_sandbox_tmp=scratch_dir is not None and not use_shim,
        )
        command = build_launch_worker_command(
            prompt_file,
            cwd,
            session_id,
            use_quartz_shim=use_shim,
            provider=provider,
            model=model,
            effort=effort,
            sandbox_off=sandbox_off,
            steer_file=child_steer,
        )
        return self.start_bash(
            command,
            timeout=timeout,
            cell_id=cell_id,
            is_worker=True,
            steer_file=host_steer,
            extra_env={"QUARTZ_STEER_FILE": child_steer},
        )

    async def wait_job(self, pid: int) -> dict[str, Any]:
        handle = self._lookup(pid)
        if handle is None:
            raise KeyError(f"Unknown bash job pid: {pid}")
        res: BashResult = await handle
        return {
            "exit_code": res.exit_code,
            "output": res.output,
            "duration": res.duration,
            "timed_out": res.timed_out,
            "dropped_lines": handle.dropped_lines,
        }

    def poll_job(self, pid: int) -> dict[str, Any]:
        handle = self._lookup(pid)
        if handle is None:
            return {"found": False, "running": False, "dropped_lines": 0, "result": None}
        res = handle.poll()
        return {
            "found": True,
            "running": handle.running,
            "dropped_lines": handle.dropped_lines,
            "result": (
                {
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
        handle = self._lookup(pid)
        if handle is None:
            return False, ""
        return True, handle.tail(lines)

    def output_job(self, pid: int) -> tuple[bool, str]:
        handle = self._lookup(pid)
        if handle is None:
            return False, ""
        return True, handle.output()

    def kill_job(self, pid: int, *, sig: int = signal.SIGTERM, grace: float = 5.0) -> bool:
        handle = self._running.get(pid)
        if handle is None:
            return False
        handle.kill(sig=sig, grace=grace)
        return True

    async def akill_job(self, pid: int, *, sig: int = signal.SIGTERM, grace: float = 1.5) -> bool:
        handle = self._running.get(pid)
        if handle is None:
            return False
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
        running_mine = [
            h
            for h in list(self._running.values())
            if h._started_cell_id == cell_id and not h._awaited
        ]
        deferred_mine = [
            h for h in self._pending_done_for_cell.pop(cell_id, []) if not h._awaited
        ]
        chunks: list[str] = []
        for handle in [*deferred_mine, *running_mine]:
            handle._awaited = True
            res = await self._await_inline(handle, chunks, cell_id=cell_id)
            if res is None:
                continue
            suffix = " · timed out" if res.timed_out else ""
            chunks.append(
                f"[bash] {handle.command}\nexit: {res.exit_code} · {res.duration}s{suffix}\n"
            )
            if res.output:
                chunks.append(res.output if res.output.endswith("\n") else res.output + "\n")
        return "".join(chunks)

    async def _await_inline(
        self, handle: BashHandle, chunks: list[str], *, cell_id: str
    ) -> BashResult | None:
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
        """Terminate every running background job and clear manager state."""
        handles = list(self._running.values())
        self._running.clear()
        self._pending_done_for_cell.clear()
        self._active_cell_ids.clear()
        for handle in handles:
            handle._awaited = True
            with contextlib.suppress(Exception):
                handle.kill(sig=signal.SIGKILL, grace=0.0)
        self._notify_bg_state()
