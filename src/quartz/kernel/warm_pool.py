"""Single-slot pre-warmed one-shot worker pool for low-latency stateless cells."""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Awaitable, Callable
from typing import Any

SpawnFn = Callable[[], Awaitable[tuple[asyncio.subprocess.Process, int | None]]]
FingerprintFn = Callable[[], tuple[Any, ...]]
KillFn = Callable[..., None]


class WarmWorkerPool:
    """Maintains at most one untouched spare worker process with an idle TTL.

    Each acquired worker is used for exactly one stateless cell and then exits,
    preserving strict per-cell isolation while eliminating the ~50 ms cold
    CPython + sandbox spawn floor between cells.
    """

    def __init__(
        self,
        *,
        enabled: bool,
        idle_ttl: float,
        validate_sandbox: Callable[[], None],
        fingerprint: FingerprintFn,
        spawn: SpawnFn,
        kill_proc_group: KillFn,
        is_closed: Callable[[], bool],
    ) -> None:
        self.enabled = enabled
        self.idle_ttl = idle_ttl
        self._validate_sandbox = validate_sandbox
        self._fingerprint = fingerprint
        self._spawn = spawn
        self._kill_proc_group = kill_proc_group
        self._is_closed = is_closed
        self._warm_proc: tuple[asyncio.subprocess.Process, int | None, tuple[Any, ...]] | None = None
        self._warm_task: asyncio.Task[None] | None = None
        self._warm_reaper: asyncio.TimerHandle | None = None

    @property
    def has_warm_worker(self) -> bool:
        return self._warm_proc is not None and self._warm_proc[0].returncode is None

    @property
    def warm_pid(self) -> int | None:
        return self._warm_proc[0].pid if self._warm_proc is not None else None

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
            proc, child_pid, _ = warm
            if proc.stdin is not None:
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            if proc.returncode is None:
                self._kill_proc_group(proc, signal.SIGKILL, sandbox_child_pid=child_pid)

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
        child_pid: int | None = None
        try:
            if self._is_closed() or not self.enabled:
                return
            self._validate_sandbox()
            fp = self._fingerprint()
            proc, child_pid = await self._spawn()
            if (
                self._is_closed()
                or not self.enabled
                or self._warm_proc is not None
                or proc.returncode is not None
                or fp != self._fingerprint()
            ):
                if proc.returncode is None:
                    self._kill_proc_group(proc, signal.SIGKILL, sandbox_child_pid=child_pid)
                return
            self._warm_proc = (proc, child_pid, fp)
            if self._warm_reaper is not None:
                self._warm_reaper.cancel()
            if self.idle_ttl > 0:
                loop = asyncio.get_running_loop()
                self._warm_reaper = loop.call_later(self.idle_ttl, self.discard)
            proc = None  # Ownership transferred to self._warm_proc.
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                self._kill_proc_group(proc, signal.SIGKILL, sandbox_child_pid=child_pid)
            raise
        except Exception:
            if proc is not None and proc.returncode is None:
                self._kill_proc_group(proc, signal.SIGKILL, sandbox_child_pid=child_pid)

    async def acquire(self) -> tuple[asyncio.subprocess.Process, int | None]:
        if self.enabled:
            if self._warm_proc is None and self._warm_task is not None and not self._warm_task.done():
                with contextlib.suppress(Exception):
                    await self._warm_task
            warm = self._warm_proc
            if warm is not None:
                self._warm_proc = None
                if self._warm_reaper is not None:
                    self._warm_reaper.cancel()
                    self._warm_reaper = None
                proc, child_pid, fp = warm
                if proc.returncode is None and fp == self._fingerprint():
                    self.schedule()
                    return proc, child_pid
                if proc.returncode is None:
                    self._kill_proc_group(proc, signal.SIGKILL, sandbox_child_pid=child_pid)
        proc, child_pid = await self._spawn()
        self.schedule()
        return proc, child_pid
