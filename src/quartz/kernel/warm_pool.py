"""Single-slot pre-warmed one-shot worker pool for low-latency stateless cells."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from collections.abc import Awaitable, Callable
from typing import Any

SpawnFn = Callable[[], Awaitable[asyncio.subprocess.Process]]
FingerprintFn = Callable[[], tuple[Any, ...]]
KillFn = Callable[..., None]


class WarmWorkerPool:
    """Maintains at most one untouched spare worker process with an idle TTL.

    Each acquired worker is used for exactly one stateless cell and then exits,
    preserving strict per-cell isolation while eliminating the ~50 ms cold
    CPython spawn floor between cells.
    """

    def __init__(
        self,
        *,
        enabled: bool,
        idle_ttl: float,
        fingerprint: FingerprintFn,
        spawn: SpawnFn,
        kill_proc_group: KillFn,
        is_closed: Callable[[], bool],
    ) -> None:
        self.enabled = enabled
        self.idle_ttl = idle_ttl
        self._fingerprint = fingerprint
        self._spawn = spawn
        self._kill_proc_group = kill_proc_group
        self._is_closed = is_closed
        self._warm_proc: tuple[asyncio.subprocess.Process, tuple[Any, ...]] | None = None
        self._warm_task: asyncio.Task[None] | None = None
        self._warm_reaper: asyncio.TimerHandle | None = None
        self._reap_tasks: set[asyncio.Task[None]] = set()

    @property
    def has_warm_worker(self) -> bool:
        return self._warm_proc is not None and self._warm_proc[0].returncode is None

    @property
    def warm_pid(self) -> int | None:
        return self._warm_proc[0].pid if self._warm_proc is not None else None

    def _kill_and_reap(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stdin is not None:
            with contextlib.suppress(Exception):
                proc.stdin.close()
        if proc.returncode is None:
            self._kill_proc_group(proc, signal.SIGKILL)
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                self._reap_sync(proc)
                return
            if not loop.is_closed():

                async def _reap() -> None:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(proc.wait(), timeout=2.0)

                task = loop.create_task(_reap())
                self._reap_tasks.add(task)
                task.add_done_callback(self._reap_tasks.discard)

    @staticmethod
    def _reap_sync(proc: asyncio.subprocess.Process) -> None:
        transport = getattr(proc, "_transport", None)
        get_extra = getattr(transport, "get_extra_info", None)
        subproc = get_extra("subprocess") if callable(get_extra) else None
        if subproc is not None and hasattr(subproc, "wait"):
            with contextlib.suppress(Exception):
                subproc.wait(timeout=0.5)
            return
        pid = getattr(proc, "pid", None)
        if isinstance(pid, int) and pid > 0:
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                try:
                    wpid, _ = os.waitpid(pid, os.WNOHANG)
                    if wpid != 0:
                        break
                except ChildProcessError, OSError:
                    break
                time.sleep(0.01)

    def discard(self) -> None:
        if self._warm_reaper is not None:
            self._warm_reaper.cancel()
            self._warm_reaper = None
        if self._warm_task is not None and not self._warm_task.done():
            self._warm_task.cancel()
        self._warm_task = None
        warm = self._warm_proc
        self._warm_proc = None
        if warm is not None:
            proc, _ = warm
            self._kill_and_reap(proc)

    def schedule(self) -> None:
        if not self.enabled or self._is_closed():
            return
        if self.has_warm_worker:
            return
        if self._warm_task is not None and not self._warm_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if loop.is_closed():
            return
        self._warm_task = loop.create_task(self._prewarm_on_loop())

    async def _prewarm_on_loop(self) -> None:
        proc: asyncio.subprocess.Process | None = None
        try:
            if self._is_closed() or not self.enabled:
                return
            fp = self._fingerprint()
            proc = await self._spawn()
            if (
                self._is_closed()
                or not self.enabled
                or self._warm_proc is not None
                or proc.returncode is not None
                or fp != self._fingerprint()
            ):
                self._kill_and_reap(proc)
                return
            self._warm_proc = (proc, fp)
            if self._warm_reaper is not None:
                self._warm_reaper.cancel()
            if self.idle_ttl > 0:
                loop = asyncio.get_running_loop()
                self._warm_reaper = loop.call_later(self.idle_ttl, self.discard)
            proc = None  # Ownership transferred to self._warm_proc.
        except asyncio.CancelledError:
            if proc is not None:
                self._kill_and_reap(proc)
            raise
        except Exception:
            if proc is not None:
                self._kill_and_reap(proc)

    async def acquire(self) -> asyncio.subprocess.Process:
        if self.enabled:
            if self._warm_proc is None and self._warm_task is not None and not self._warm_task.done():
                with contextlib.suppress(Exception):
                    await asyncio.shield(self._warm_task)
            warm = self._warm_proc
            if warm is not None:
                self._warm_proc = None
                if self._warm_reaper is not None:
                    self._warm_reaper.cancel()
                    self._warm_reaper = None
                proc, fp = warm
                if proc.returncode is None and fp == self._fingerprint():
                    self.schedule()
                    return proc
                self._kill_and_reap(proc)
        proc = await self._spawn()
        self.schedule()
        return proc
