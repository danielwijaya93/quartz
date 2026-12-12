"""Client managing stateless one-shot Python cell subprocesses and host-managed bash jobs."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, cast

from quartz.asyncbridge import get_kernel_bridge, run_on_loop
from quartz.kernel.base import CellResult
from quartz.kernel.client_transport import KernelClientTransport
from quartz.kernel.helpers import load_helpers
from quartz.kernel.host_bash import INLINE_WAIT_UNSET, HostBashManager
from quartz.kernel.host_rpc import _HOST_IMAGE_SINK, HostRpcHandler
from quartz.kernel.types import DEFAULT_CELL_TIMEOUT_S, BashJobInfo, HelperListResult, KernelRpcFrame
from quartz.kernel.warm_pool import WarmWorkerPool

logger = logging.getLogger(__name__)

__all__ = [
    "_HOST_IMAGE_SINK",
    "CellResult",
    "KernelClient",
]


class KernelClient(KernelClientTransport):
    """Stateless one-shot Python execution kernel with host-managed background bash jobs.

    Spawns a fresh Python process per ``exec_cell()`` call (0 MB idle kernel RAM,
    no persistent namespace or dill snapshots), while keeping ``bash()`` /
    ``launch_worker()`` jobs and the ``git``/``gh``/``quartz`` host bridge alive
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
    ) -> None:
        super().__init__(cwd)
        self._active_procs = {}
        self._io_loop = None
        self._closed = False
        self._interrupted_cells = set()
        self._stderr_tail = deque(maxlen=40)
        self._warm_pool = WarmWorkerPool(
            enabled=prewarm,
            idle_ttl=warm_idle_ttl,
            fingerprint=self._warm_spawn_fingerprint,
            spawn=self._spawn_oneshot_proc,
            kill_proc_group=self._kill_proc_group,
            is_closed=lambda: self._closed,
        )
        self._host_mcp_override = host_mcp
        self._bash_manager = HostBashManager(
            cwd=self.cwd,
            spawn_spec=self._build_bash_spawn_spec,
            on_bg_update=self._on_host_bg_update,
            on_event=self._push_event,
        )
        self._host_rpc = HostRpcHandler(
            cwd=self.cwd,
            shared_host_mcp=shared_host_mcp,
            bash_manager=self._bash_manager,
        )

    def _on_host_bg_update(self, count: int, jobs: list[BashJobInfo]) -> None:
        self._update_bg_jobs(jobs)
        self._update_bg_count(count)

    def _get_host_mcp(self) -> Any:
        return self._host_rpc.get_host_mcp()

    def set_todo_handler(self, handler: Any) -> None:
        """Register (or clear) the host handler for `todo.update` RPCs."""
        self._host_rpc.set_todo_handler(handler)

    def _ensure_host_loop(self) -> asyncio.AbstractEventLoop:
        return self._ensure_io_loop()

    async def astart(self, timeout: float = 10.0) -> None:
        """Bind the I/O loop on the current event loop and pre-warm one spare worker."""
        del timeout
        self._closed = False
        self._io_loop = asyncio.get_running_loop()
        self._register_atexit()
        self._warm_pool.schedule()

    def start(self, timeout: float = 10.0) -> None:
        """Bind the I/O loop synchronously (spawns zero workers)."""
        del timeout
        self._closed = False
        self._io_loop = get_kernel_bridge().loop
        self._register_atexit()

    def configure(
        self,
        *,
        headless: bool | None = None,
        inline_wait_s: float | object | None = INLINE_WAIT_UNSET,
    ) -> None:
        self._apply_config_values(headless=headless)
        self._bash_manager.configure(headless=headless, inline_wait_s=inline_wait_s)

    async def _exec_cell_on_io_loop(
        self, cell_id: str, code: str, timeout: float | None
    ) -> CellResult:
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
        cfut = asyncio.run_coroutine_threadsafe(
            self._exec_cell_on_io_loop(cell_id, code, timeout), io_loop
        )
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

    def running_bash_count(self, timeout: float = 5.0) -> int:
        del timeout
        return self._bash_manager.running_count()

    def running_bash_jobs(self) -> list[BashJobInfo]:
        """Return the live merged job list: manager jobs plus pushed extras.

        The manager list is read fresh on every query because detached jobs
        cannot refresh this client's pushed cache: their supervisor is an
        independent process with no channel back, so a detached start in
        another session, a fresh session's first query, and a detached
        finish are all invisible to a cache-only read. The manager merges
        tracked jobs with the on-disk detached registry. Pushed entries the
        manager does not know (legacy ``bg_jobs`` frames) are kept, except
        stale ``bash-detached`` copies, which the live list supersedes --
        an already-finished detached job must not reappear from cache.
        """
        live: list[dict[str, Any]] = self._bash_manager.running_jobs()
        # Compare pids as strings: a pushed frame may carry a pid as text
        # while the manager carries it as an int (or the other way round).
        live_pids = {str(job.get("pid")) for job in live if job.get("pid") is not None}
        extra: list[dict[str, Any]] = []
        for job in self._live_bash_jobs():
            if job.get("kind") == "bash-detached":
                continue
            pid = job.get("pid")
            if isinstance(pid, (int, str)) and not isinstance(pid, bool) and str(pid) in live_pids:
                continue
            extra.append(job)
        merged: list[dict[str, Any]] = [*live, *extra]
        self._update_bg_jobs(merged)
        self._update_bg_count(len(merged))
        return cast(list[BashJobInfo], merged)

    async def abash_tail(self, pid: int, lines: int = 20, timeout: float = 5.0) -> tuple[bool, str]:
        del timeout
        return self._bash_manager.tail_job(pid, lines)

    def bash_tail(self, pid: int, lines: int = 20, timeout: float = 5.0) -> tuple[bool, str]:
        del timeout
        return self._bash_manager.tail_job(pid, lines)

    async def akill_bash(self, pid: int, timeout: float = 5.0) -> bool:
        grace = min(1.5, max(0.2, timeout * 0.3))
        return await self._bash_manager.akill_job(pid, grace=grace)

    def kill_bash(self, pid: int, timeout: float = 5.0) -> bool:
        del timeout
        return self._bash_manager.kill_job(pid)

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
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(proc.pid, signal.SIGINT)

    async def aclose(self) -> None:
        self._closed = True
        self._unregister_atexit()
        self._warm_pool.discard()
        self.interrupt()
        for proc in list(self._active_procs.values()):
            if proc.returncode is None:
                self._kill_proc_group(proc, signal.SIGKILL)
        self._bash_manager.close_all()
        await self._host_rpc.aclose()
        self.wake_event_waiters(result=False)

    def close(self) -> None:
        self._closed = True
        self._unregister_atexit()
        self.interrupt()
        for proc in list(self._active_procs.values()):
            if proc.returncode is None:
                self._kill_proc_group(proc, signal.SIGKILL)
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
