"""Client managing stateless one-shot Python cell subprocesses and host-managed bash jobs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import sys
import time
import uuid
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from quartz.asyncbridge import get_kernel_bridge, run_on_loop
from quartz.kernel.base import BaseKernel, CellResult
from quartz.kernel.cron import HostCronManager
from quartz.kernel.helpers import load_helpers
from quartz.kernel.host_bash import INLINE_WAIT_UNSET, HostBashManager
from quartz.kernel.host_rpc import _HOST_IMAGE_SINK, HostRpcHandler
from quartz.kernel.types import DEFAULT_CELL_TIMEOUT_S, MAX_TIMEOUT_S, BashJobInfo, HelperListResult, KernelRpcFrame
from quartz.kernel.warm_pool import WarmWorkerPool
from quartz.kernel.zygote import get_shared_zygote, zygote_supported

logger = logging.getLogger(__name__)

# Raised above asyncio's default 64 KiB StreamReader limit so large stdout dumps
# and base64 image/file frames never fail with LimitOverrunError.
_STREAM_READER_LIMIT = 64 * 1024 * 1024
_PKG_ROOT = str(Path(__file__).resolve().parent.parent.parent)

__all__ = [
    "_HOST_IMAGE_SINK",
    "CellResult",
    "KernelClient",
]


class KernelClient(BaseKernel):
    """Stateless one-shot Python execution kernel with host-managed background bash jobs.

    Spawns a fresh Python process per ``exec_cell()`` call (0 MB idle kernel RAM,
    no persistent namespace or dill snapshots), while keeping ``bash()`` jobs
    and the ``git``/``gh``/``quartz`` host bridge alive
    on the host across cells.
    """

    def __init__(
        self,
        cwd: Path | None = None,
        *,
        host_mcp: bool | None = None,
        shared_host_mcp: bool = False,
        prewarm: bool = True,
        warm_idle_ttl: float = 30.0,
        session_id: str | None = None,
        adopt_detached: bool = True,
    ) -> None:
        super().__init__(cwd)
        self._active_procs = {}
        self._io_loop = None
        self._closed = False
        self._interrupted_cells = set()
        self._stderr_tail = deque(maxlen=40)
        self._env_raw_cache: Any = None
        self._env_rev = 0
        self._worker_env_cache: tuple[tuple[Any, ...], dict[str, str]] | None = None
        self._warm_pool = WarmWorkerPool(
            enabled=prewarm,
            idle_ttl=warm_idle_ttl,
            fingerprint=self._warm_spawn_fingerprint,
            spawn=self._spawn_oneshot_proc,
            kill_proc_group=self._kill_proc_group,
            is_closed=lambda: self._closed,
        )
        self._host_mcp_override = host_mcp
        self._session_id: str | None = session_id
        self._bash_manager = HostBashManager(
            cwd=self.cwd,
            spawn_spec=self._build_bash_spawn_spec,
            on_event=self._push_event,
            session_id=session_id,
            adopt_detached=adopt_detached,
        )
        self._cron_manager = HostCronManager(
            on_event=self._push_event,
        )
        self._cron_persist_session: str | None = None
        if session_id:
            self._configure_cron_persist(session_id)
        self._host_rpc = HostRpcHandler(
            cwd=self.cwd,
            shared_host_mcp=shared_host_mcp,
            bash_manager=self._bash_manager,
            cron_manager=self._cron_manager,
        )

    def _configure_cron_persist(self, session_id: str) -> None:
        """Attach the per-session cron persist file and re-arm saved jobs.

        Cron definitions live at ``~/.quartz/cron/<session_id>.json`` (or
        ``$QUARTZ_CRON_DIR``) so schedules survive host-process death. Loaded
        once per distinct session id for this client.
        """
        sid = str(session_id or "").strip()
        if not sid or self._cron_persist_session == sid:
            return
        self._cron_persist_session = sid
        override = os.environ.get("QUARTZ_CRON_DIR", "").strip()
        base = Path(override).expanduser() if override else Path.home() / ".quartz" / "cron"
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", sid)
        with contextlib.suppress(Exception):
            self._cron_manager.set_persist_file(base / f"{safe}.json", load=True)

    def _is_wait_closed(self) -> bool:
        return self._closed

    def _host_mcp_enabled(self) -> bool:
        return True if self._host_mcp_override is None else self._host_mcp_override

    def _environ_revision(self) -> int:
        raw = getattr(os.environ, "_data", None)
        if isinstance(raw, dict):
            if self._env_raw_cache is None or raw != self._env_raw_cache:
                self._env_raw_cache = raw.copy()
                self._env_rev += 1
            return self._env_rev
        snap = frozenset(os.environ.items())
        if self._env_raw_cache is None or snap != self._env_raw_cache:
            self._env_raw_cache = snap
            self._env_rev += 1
        return self._env_rev

    def _build_env(self, *, for_worker: bool) -> dict[str, str]:
        env_rev = self._environ_revision()
        scratch = str(self._scratch_dir) if self._scratch_dir is not None else None
        env_session_id = self._session_id or self._bash_manager.session_id
        if for_worker:
            host_mcp = self._host_mcp_enabled()
            cache_key = (env_rev, scratch, env_session_id, host_mcp)
            cached = self._worker_env_cache
            if cached is not None and cached[0] == cache_key:
                return cached[1]
            env = os.environ.copy()
            if scratch is not None:
                env["QUARTZ_SCRATCH_DIR"] = scratch
            if env_session_id:
                env["QUARTZ_SESSION_ID"] = env_session_id
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{_PKG_ROOT}{os.pathsep}{existing_pp}" if existing_pp else _PKG_ROOT
            if host_mcp:
                env["QUARTZ_HOST_MCP"] = "1"
            self._worker_env_cache = (cache_key, env)
            return env
        env = os.environ.copy()
        if scratch is not None:
            env["QUARTZ_SCRATCH_DIR"] = scratch
        if env_session_id:
            env["QUARTZ_SESSION_ID"] = env_session_id
        return env

    def _build_spawn_cmd_and_env(self) -> tuple[list[str], dict[str, str]]:
        return [sys.executable, "-m", "quartz.kernel.worker"], self._build_env(for_worker=True)

    def _build_bash_spawn_spec(self, _command: str) -> tuple[list[str] | None, dict[str, str]]:
        return None, self._build_env(for_worker=False)

    def _ensure_io_loop(self) -> asyncio.AbstractEventLoop:
        if self._io_loop is not None and self._io_loop.is_running() and not self._io_loop.is_closed():
            return self._io_loop
        try:
            running = asyncio.get_running_loop()
            if running.is_running() and not running.is_closed():
                self._io_loop = running
                return running
        except RuntimeError:
            pass
        self._io_loop = get_kernel_bridge().loop
        return self._io_loop

    @staticmethod
    def _write_stdin_frame(proc: asyncio.subprocess.Process, payload: Mapping[str, Any]) -> None:
        if proc.stdin is None or proc.returncode is not None:
            return
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with contextlib.suppress(OSError, RuntimeError, BrokenPipeError):
            proc.stdin.write(line)

    def _kill_proc_group(
        self,
        proc: asyncio.subprocess.Process,
        sig: int = signal.SIGKILL,
    ) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, sig)
        if sig == signal.SIGKILL:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()

    async def _drain_stderr(self, stream: asyncio.StreamReader, tail: deque[str]) -> None:
        try:
            while raw := await stream.readline():
                text = raw.decode("utf-8", errors="replace").rstrip()
                if text:
                    tail.append(text)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("One-shot cell stderr reader ended", exc_info=True)

    def _dispatch_cell_frame(
        self,
        msg: KernelRpcFrame,
        write_fn: Any,
        result_fut: asyncio.Future[KernelRpcFrame],
        rpc_tasks: set[asyncio.Task[None]],
        stdout_tail: deque[str] | None,
    ) -> bool:
        """Handle one JSON frame from a one-shot cell worker; return True when exec_result arrives."""
        msg_type = msg.get("type")
        if msg_type == "host_request":
            task = asyncio.create_task(self._host_rpc.handle_request(msg, write_fn))
            rpc_tasks.add(task)
            task.add_done_callback(rpc_tasks.discard)
            return False
        if msg_type == "host_cancel":
            self._host_rpc.cancel_request(str(msg.get("id") or ""))
            return False
        if msg_type == "stdout_chunk":
            if stdout_tail is not None and (chunk_text := str(msg.get("text") or "")):
                stdout_tail.append(chunk_text)
            return False
        if msg_type == "exec_result":
            if not result_fut.done():
                result_fut.set_result(msg)
            return True
        self._handle_common_proto_message(dict(msg))
        return False

    async def _read_cell_stdout(
        self,
        proc: asyncio.subprocess.Process,
        stream: asyncio.StreamReader,
        result_fut: asyncio.Future[KernelRpcFrame],
        rpc_tasks: set[asyncio.Task[None]],
        stdout_tail: deque[str] | None = None,
    ) -> None:
        def _write(frame: dict[str, Any]) -> None:
            self._write_stdin_frame(proc, frame)

        try:
            while raw := await stream.readline():
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg: KernelRpcFrame = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if self._dispatch_cell_frame(msg, _write, result_fut, rpc_tasks, stdout_tail):
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("One-shot cell stdout reader ended", exc_info=True)

    async def _wait_for_result(
        self,
        result_fut: asyncio.Future[KernelRpcFrame],
        proc: asyncio.subprocess.Process,
        timeout: float | None,
    ) -> KernelRpcFrame | None:
        if result_fut.done():
            return result_fut.result()
        wait_task = asyncio.create_task(proc.wait())
        try:
            done, _ = await asyncio.wait(
                {result_fut, wait_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if result_fut in done:
                return result_fut.result()
            if wait_task in done:
                with contextlib.suppress(TimeoutError):
                    return await asyncio.wait_for(asyncio.shield(result_fut), timeout=0.2)
            return None
        finally:
            if not wait_task.done():
                wait_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await wait_task

    async def _cleanup_oneshot_proc(
        self,
        cell_id: str,
        proc: asyncio.subprocess.Process,
        rpc_tasks: set[asyncio.Task[None]],
        stdout_task: asyncio.Task[None],
        stderr_task: asyncio.Task[None],
    ) -> None:
        self._active_procs.pop(cell_id, None)
        self._interrupted_cells.discard(cell_id)
        for task in list(rpc_tasks):
            task.cancel()
        if proc.stdin is not None:
            with contextlib.suppress(Exception):
                proc.stdin.close()
        if proc.returncode is None:
            self._kill_proc_group(proc, signal.SIGKILL)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)
        stdout_task.cancel()
        stderr_task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)

    def _format_incomplete_cell(
        self,
        cell_id: str,
        proc: asyncio.subprocess.Process,
        timeout: float | None,
        stderr_tail: deque[str],
        stdout_tail: deque[str] | None = None,
    ) -> KernelRpcFrame:
        partial_stdout = "".join(stdout_tail)[-8192:] if stdout_tail else ""
        if cell_id in self._interrupted_cells:
            return {
                "type": "exec_result",
                "id": cell_id,
                "ok": False,
                "stdout": partial_stdout,
                "stderr": "KeyboardInterrupt: cell execution interrupted\n",
                "result": None,
            }
        if proc.returncode is None:
            self._kill_proc_group(proc, signal.SIGKILL)
            secs = f"{timeout:g}" if isinstance(timeout, (int, float)) else "?"
            nxt = min(max(float(timeout) * 3, 60.0), MAX_TIMEOUT_S) if isinstance(timeout, (int, float)) else 600.0
            if self._headless:
                hint = (
                    f"[hint] Cell timed out after {secs}s and was killed. Decide: re-call with a larger "
                    f"timeout (timeout={nxt:g}) if the work just needs longer, split it into smaller cells, "
                    "or run long commands via spawn(..., timeout=...) (await wait_job(pid) if needed; never poll). "
                    "Set timeout upfront for known long builds/tests/installs.\n"
                )
            else:
                hint = (
                    f"[hint] Cell timed out after {secs}s and was killed. For long commands (builds, full test suites, "
                    "installs, gh run watch, deploys), use spawn(..., timeout=600) and end your turn "
                    "([bash-done] wakes you; never poll; use await wait_job(pid) only if blocking). "
                    f"For long pure-Python work, split it or raise cell timeout (timeout={nxt:g}).\n"
                )
            return {
                "type": "exec_result",
                "id": cell_id,
                "ok": False,
                "stdout": partial_stdout,
                "stderr": f"TimeoutError: cell execution timed out after {secs}s\n{hint}",
                "result": None,
            }
        tail_txt = "\n".join(stderr_tail)
        msg = f"Cell process exited unexpectedly (exit code {proc.returncode})"
        return {"type": "error", "error": f"{msg}:\n{tail_txt}" if tail_txt else msg}

    async def _spawn_oneshot_proc(self) -> Any:
        cmd, env = self._build_spawn_cmd_and_env()
        if zygote_supported() and cmd == [sys.executable, "-m", "quartz.kernel.worker"]:
            zygote = get_shared_zygote(_PKG_ROOT)
            if not zygote.unavailable:
                try:
                    return await zygote.spawn(
                        cwd=str(self.cwd),
                        env=env,
                        limit=_STREAM_READER_LIMIT,
                    )
                except Exception:
                    logger.debug("Zygote spawn failed; falling back to subprocess", exc_info=True)
        return await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.cwd),
            env=env,
            start_new_session=True,
            limit=_STREAM_READER_LIMIT,
        )

    def _warm_spawn_fingerprint(self) -> tuple[Any, ...]:
        scratch = str(self._scratch_dir) if self._scratch_dir is not None else None
        sid = self._session_id or self._bash_manager.session_id
        return (
            str(self.cwd),
            scratch,
            sid,
            self._host_mcp_enabled(),
            self._environ_revision(),
        )

    async def _run_oneshot_cell_on_loop(self, cell_id: str, code: str, timeout: float | None) -> KernelRpcFrame:
        self._closed = False
        self._interrupted_cells.discard(cell_id)
        proc = await self._warm_pool.acquire()
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        io_loop = asyncio.get_running_loop()
        self._active_procs[cell_id] = proc
        stderr_tail: deque[str] = deque(maxlen=40)
        stdout_tail: deque[str] = deque(maxlen=64)
        self._stderr_tail = stderr_tail
        result_fut: asyncio.Future[KernelRpcFrame] = io_loop.create_future()
        rpc_tasks: set[asyncio.Task[None]] = set()
        stdout_task = asyncio.create_task(self._read_cell_stdout(proc, proc.stdout, result_fut, rpc_tasks, stdout_tail))
        stderr_task = asyncio.create_task(self._drain_stderr(proc.stderr, stderr_tail))
        try:
            mcp_servers = self._host_rpc.list_allowed_mcp_servers() if self._host_mcp_enabled() else None
            self._write_stdin_frame(
                proc,
                {
                    "type": "exec",
                    "id": cell_id,
                    "code": code,
                    "headless": self._headless,
                    "mcp_servers": mcp_servers,
                },
            )
            with contextlib.suppress(OSError, RuntimeError):
                await proc.stdin.drain()
            resp = await self._wait_for_result(result_fut, proc, timeout)
            if resp is not None:
                return resp
            return self._format_incomplete_cell(cell_id, proc, timeout, stderr_tail, stdout_tail)
        finally:
            await self._cleanup_oneshot_proc(cell_id, proc, rpc_tasks, stdout_task, stderr_task)

    def _get_host_mcp(self) -> Any:
        return self._host_rpc.get_host_mcp()

    def reload_mcp(self) -> None:
        """Drop cached host MCP sessions so subsequent calls reload mcp.json."""
        self._host_rpc.reload_mcp()

    def set_todo_handler(self, handler: Any) -> None:
        """Register (or clear) the host handler for `todo.update` RPCs."""
        self._host_rpc.set_todo_handler(handler)

    def _ensure_host_loop(self) -> asyncio.AbstractEventLoop:
        return self._ensure_io_loop()

    async def astart(self, timeout: float = 10.0) -> None:
        """Bind the I/O loop on the current event loop and pre-warm one spare worker."""
        del timeout
        self._closed = False
        self._cron_manager.reopen()
        self._io_loop = asyncio.get_running_loop()
        self._register_atexit()
        self._warm_pool.schedule()

    def start(self, timeout: float = 10.0) -> None:
        """Bind the I/O loop synchronously (spawns zero workers)."""
        del timeout
        self._closed = False
        self._cron_manager.reopen()
        self._io_loop = get_kernel_bridge().loop
        self._register_atexit()

    def configure(
        self,
        *,
        headless: bool | None = None,
        channel: bool | None = None,
        inline_wait_s: float | object | None = INLINE_WAIT_UNSET,
        scratch_dir: Path | None = None,
        session_id: str | None = None,
        env_session_id: str | None = None,
    ) -> None:
        self._apply_config_values(headless=headless, scratch_dir=scratch_dir)
        if env_session_id is not None:
            self._session_id = env_session_id.strip() or None
        if session_id is not None:
            self._session_id = session_id.strip() or None
            if self._session_id:
                self._configure_cron_persist(self._session_id)
            self._bash_manager.configure(
                headless=headless,
                channel=channel,
                inline_wait_s=inline_wait_s,
                session_id=session_id,
            )
        else:
            self._bash_manager.configure(headless=headless, channel=channel, inline_wait_s=inline_wait_s)

    async def _exec_cell_on_io_loop(self, cell_id: str, code: str, timeout: float | None) -> CellResult:
        self._bash_manager.begin_cell(cell_id)
        try:
            resp = await self._run_oneshot_cell_on_loop(cell_id, code, timeout)
            result = self._format_exec_response(resp, include_notice=True)
            if self._headless:
                inline_out = await self._bash_manager.run_cell_jobs_inline(cell_id)
                if inline_out:
                    result.stdout = f"{result.stdout}{inline_out}"
            return result
        finally:
            self._bash_manager.end_cell(cell_id)

    async def exec_cell(self, code: str, timeout: float | None = DEFAULT_CELL_TIMEOUT_S) -> CellResult:
        """Execute ``code`` in a fresh one-shot Python subprocess at ``self.cwd``."""
        cell_id = uuid.uuid4().hex[:8]
        io_loop = self._ensure_io_loop()
        caller_loop = asyncio.get_running_loop()
        if caller_loop is io_loop:
            return await self._exec_cell_on_io_loop(cell_id, code, timeout)
        cfut = asyncio.run_coroutine_threadsafe(self._exec_cell_on_io_loop(cell_id, code, timeout), io_loop)
        return await asyncio.wrap_future(cfut)

    async def alist_helpers(self, timeout: float = 5.0) -> HelperListResult:
        del timeout
        return self.list_helpers()

    def list_helpers(self, timeout: float = 5.0) -> HelperListResult:
        """Discover built-in and custom helpers directly on the host (zero subprocesses)."""
        del timeout
        loaded = load_helpers(cwd=self.cwd)
        return {
            "helpers": [
                {
                    "name": h.name,
                    "source": h.source,
                    "signature": h.signature,
                    "doc": h.doc,
                    "file_path": h.file_path,
                }
                for h in loaded.infos.values()
            ],
            "warnings": list(loaded.warnings),
        }

    def add_cron(self, schedule: str, prompt: str, *, max_runs: int | None = None) -> BashJobInfo:
        return cast(BashJobInfo, self._cron_manager.add(schedule, prompt, max_runs=max_runs))

    def list_crons(self) -> list[BashJobInfo]:
        return cast(list[BashJobInfo], self._cron_manager.list_jobs())

    def cancel_cron(self, job_id: str) -> bool:
        return self._cron_manager.cancel(job_id)

    def cancel_all_crons(self) -> int:
        return self._cron_manager.cancel_all()

    def running_cron_count(self) -> int:
        return self._cron_manager.running_count()

    def running_bash_count(self, timeout: float = 5.0) -> int:
        del timeout
        return self._bash_manager.running_count() + self._cron_manager.running_count()

    def running_bash_jobs(self) -> list[BashJobInfo]:
        """Return the live merged job list: cron jobs + bash manager jobs."""
        return cast(list[BashJobInfo], [*self._cron_manager.running_jobs(), *self._bash_manager.running_jobs()])

    def all_bash_jobs(self, *, finished_limit: int = 20) -> list[BashJobInfo]:
        """Return running background jobs followed by recently finished jobs."""
        running = self.running_bash_jobs()
        running_pids = {str(job.get("pid")) for job in running if job.get("pid") is not None}
        finished_pool = [
            *self._cron_manager.finished_jobs(limit=finished_limit),
            *self._bash_manager.finished_jobs(limit=finished_limit),
        ]
        finished_pool.sort(key=lambda item: float(item.get("started_at") or 0.0), reverse=True)
        finished = [job for job in finished_pool if str(job.get("pid")) not in running_pids][: max(0, finished_limit)]
        return cast(list[BashJobInfo], [*running, *finished])

    @staticmethod
    def _is_cron_id(pid: int | str) -> bool:
        return isinstance(pid, str) and not pid.isdigit()

    async def abash_tail(self, pid: int | str, lines: int = 20, timeout: float = 5.0) -> tuple[bool, str]:
        del timeout
        if self._is_cron_id(pid):
            return self._cron_manager.describe_job_output(str(pid))
        return self._bash_manager.tail_job(int(pid), lines)

    def bash_tail(self, pid: int | str, lines: int = 20, timeout: float = 5.0) -> tuple[bool, str]:
        del timeout
        if self._is_cron_id(pid):
            return self._cron_manager.describe_job_output(str(pid))
        return self._bash_manager.tail_job(int(pid), lines)

    def bash_output(self, pid: int | str, timeout: float = 5.0) -> tuple[bool, str]:
        del timeout
        if self._is_cron_id(pid):
            return self._cron_manager.describe_job_output(str(pid))
        return self._bash_manager.output_job(int(pid))

    async def akill_bash(self, pid: int | str, timeout: float = 5.0) -> bool:
        if self._is_cron_id(pid):
            return self._cron_manager.cancel(str(pid))
        grace = min(1.5, max(0.2, timeout * 0.3))
        return await self._bash_manager.akill_job(int(pid), grace=grace)

    def kill_bash(self, pid: int | str, timeout: float = 5.0) -> bool:
        del timeout
        if self._is_cron_id(pid):
            return self._cron_manager.cancel(str(pid))
        return self._bash_manager.kill_job(int(pid))

    def wait_for_events(self, timeout: float = 1.0) -> list[KernelRpcFrame]:
        deadline = time.monotonic() + timeout
        with self._events_cond:
            while not self._events and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._events_cond.wait(timeout=remaining)
            events = cast(list[KernelRpcFrame], list(self._events))
            self._events.clear()
        return events

    def interrupt(self) -> None:
        """Interrupt all currently running one-shot cell subprocesses and host RPCs."""
        self._interrupted_cells.update(self._active_procs.keys())
        self._host_rpc.cancel_all()
        for proc in list(self._active_procs.values()):
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGINT)
                except ProcessLookupError:
                    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                        os.kill(proc.pid, signal.SIGINT)
                except PermissionError, OSError:
                    pass

    async def aclose(self) -> None:
        self._closed = True
        self._unregister_atexit()
        self._warm_pool.discard()
        self.interrupt()
        for proc in list(self._active_procs.values()):
            if proc.returncode is None:
                self._kill_proc_group(proc, signal.SIGKILL)
        self._bash_manager.close_all()
        self._cron_manager.close_all()
        await self._host_rpc.aclose()
        self.wake_event_waiters(result=False)

    def close(self) -> None:
        self._closed = True
        self._unregister_atexit()
        self.interrupt()
        for proc in list(self._active_procs.values()):
            if proc.returncode is None:
                self._kill_proc_group(proc, signal.SIGKILL)
        self._cron_manager.close_all()
        io_loop = self._io_loop
        mcp_closed = False
        if io_loop is not None and io_loop.is_running() and not io_loop.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is io_loop:
                self._warm_pool.discard()
                self._bash_manager.close_all()
            else:
                with contextlib.suppress(Exception):
                    run_on_loop(io_loop, self._aclose_on_loop(), timeout=4.0)
                    mcp_closed = True
        else:
            self._warm_pool.discard()
            self._bash_manager.close_all()
        if not mcp_closed:
            self._host_rpc.close_mcp()
        self.wake_event_waiters(result=False)

    async def _aclose_on_loop(self) -> None:
        self._warm_pool.discard()
        self._bash_manager.close_all()
        await self._host_rpc.aclose()
