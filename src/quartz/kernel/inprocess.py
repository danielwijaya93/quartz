"""Single-process stateless Python execution kernel driving :class:`KernelWorker` in-process.

Eliminates the second Python interpreter subprocess for headless ``quartz -p``
workers (``QUARTZ_INPROCESS_KERNEL=1``) on memory-constrained hosts.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
import json
import os
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quartz.asyncbridge import AsyncBridge
from quartz.kernel.base import BaseKernel, CellResult
from quartz.kernel.host_bash import INLINE_WAIT_UNSET

__all__ = ["InProcessKernel"]


class _ProtoSink:
    """File-like sink capturing JSONL frames written by ``KernelWorker._send``."""

    def __init__(self, on_message: Callable[[dict[str, Any]], Any]) -> None:
        self._on_message = on_message
        self._buf = ""

    def write(self, data: str) -> int:
        self._buf += data
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            line = line.strip()
            if not line:
                continue
            with contextlib.suppress(json.JSONDecodeError):
                msg = json.loads(line)
                if isinstance(msg, dict):
                    self._on_message(msg)
        return len(data)

    def flush(self) -> None:
        return None


def _kill_handles(worker: Any) -> None:
    """Terminate every bash job the in-process worker still owns (runs on the loop)."""
    for handle in list(worker._handles):
        handle._awaited = True
        with contextlib.suppress(Exception):
            handle.kill()
    worker._handles.clear()


class InProcessKernel(BaseKernel):
    """In-process stateless implementation of the :class:`~quartz.kernel.base.Kernel` protocol."""

    def __init__(self, cwd: Path | None = None) -> None:
        super().__init__(cwd)
        self._worker: Any = None
        self._bridge: AsyncBridge | None = None
        self._active_task: asyncio.Task[Any] | None = None
        self._task_lock = threading.Lock()
        self._closed = False

    def _is_wait_closed(self) -> bool:
        return self._closed

    @property
    def running_bash_count(self) -> int:
        return self._running_bash_count

    @property
    def running_bash_jobs(self) -> list[dict[str, Any]]:
        return list(self._running_bash_jobs)

    def start(self, timeout: float = 10.0) -> None:
        if self._bridge is not None and self._bridge.running and self._worker is not None:
            return
        from quartz.kernel.worker import KernelWorker

        self._closed = False
        os.chdir(self.cwd)
        bridge = AsyncBridge("quartz-inprocess-kernel")
        try:
            worker = bridge.call(
                functools.partial(
                    KernelWorker,
                    proto_out=_ProtoSink(self._handle_common_proto_message),
                    isolate_stdio=False,
                    host_bash=False,
                    base_cwd=self.cwd,
                ),
                timeout=timeout,
            )
        except BaseException:
            bridge.close()
            raise
        if self._configured:
            worker.headless = self._headless
        self._bridge = bridge
        self._worker = worker
        self._register_atexit()

    def _ensure_started(self) -> None:
        if self._bridge is None or not self._bridge.running or self._worker is None:
            self.start()

    def configure(
        self,
        *,
        headless: bool | None = None,
        inline_wait_s: float | object | None = INLINE_WAIT_UNSET,
    ) -> None:
        self._apply_config_values(headless=headless)
        worker, bridge = self._worker, self._bridge
        if worker is None or bridge is None or not bridge.running:
            return
        apply = functools.partial(worker.configure, headless=headless, inline_wait_s=inline_wait_s)
        if bridge.is_loop_thread():
            apply()
            return
        with contextlib.suppress(RuntimeError):
            bridge.call(apply)

    async def _run_cell_tracked(self, cell_id: str, code: str) -> dict[str, Any]:
        """Run one cell on the kernel loop, publishing it for :meth:`interrupt`."""
        task = asyncio.create_task(self._worker._exec_cell(cell_id, code))
        with self._task_lock:
            self._active_task = task
        try:
            return await task
        finally:
            with self._task_lock:
                if self._active_task is task:
                    self._active_task = None

    async def exec_cell(self, code: str, timeout: float | None = 300.0) -> CellResult:
        self._ensure_started()
        assert self._bridge is not None and self._worker is not None
        cell_id = uuid.uuid4().hex[:8]
        future = self._bridge.submit(self._run_cell_tracked, cell_id, code)
        try:
            resp = await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout)
        except TimeoutError:
            self.interrupt()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.wrap_future(future), timeout=1.0)
            return CellResult(
                ok=False, stdout="", stderr=f"Cell execution timed out after {timeout}s\n", result=None
            )
        except concurrent.futures.CancelledError:
            return CellResult(
                ok=False, stdout="", stderr="KeyboardInterrupt: cell execution cancelled\n", result=None
            )
        return self._format_exec_response(resp)

    def interrupt(self) -> None:
        with self._task_lock:
            task = self._active_task
        bridge = self._bridge
        if task is None or bridge is None or not bridge.running:
            return
        if bridge.is_loop_thread():
            task.cancel()
            return
        with contextlib.suppress(RuntimeError):
            bridge.call(task.cancel)

    def list_helpers(self, timeout: float = 5.0) -> dict[str, Any]:
        del timeout
        self._ensure_started()
        assert self._worker is not None
        return self._worker.list_helpers()

    def close(self) -> None:
        self._closed = True
        self._unregister_atexit()
        self.interrupt()
        worker, self._worker = self._worker, None
        bridge, self._bridge = self._bridge, None
        if worker is not None and bridge is not None and bridge.running and not bridge.is_loop_thread():
            with contextlib.suppress(Exception):
                bridge.call(functools.partial(_kill_handles, worker), timeout=2.0)
        if bridge is not None:
            bridge.close()
        self._running_bash_count = 0
        self._running_bash_jobs.clear()
        self.wake_event_waiters(result=False)
