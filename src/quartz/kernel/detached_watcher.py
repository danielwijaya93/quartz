"""Host-side watchers for detached bash jobs.

A detached supervisor outlives its session and writes ``result.json`` on
exit, but nothing wakes the agent for that write. One asyncio task per
detached pid polls ``result.json`` cheaply (at most once a second) and
reports through the same ``on_event`` callback tracked jobs use:

- ``bash_done``: same shape as tracked completion (``type``/``event``/
  ``pid``/``command``/``exit_code``/``duration``/``timed_out``/``tail``),
  plus ``detached: True``. ``pid`` is the supervisor pid from ``meta.json``.

Already-finished choice: watchers are only started for jobs observed
running (no ``result.json`` and alive). A job that finishes after its
watcher starts emits ``bash_done`` exactly once, at first observation of
``result.json`` (or of a dead supervisor with no result, exit_code -1).
Jobs already finished before a watcher starts get no retrospective event;
adoption therefore never replays history into a new session.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import errno
import logging
import os
import platform
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quartz.kernel.detached_jobs import DetachedJobRegistry
from quartz.kernel.helpers import _truncate

logger = logging.getLogger(__name__)

__all__ = ["DetachedJobWatchers", "watch_detached_job"]

_MAX_POLL_S = 1.0
_POST_EXIT_POLL_S = 0.01
_POST_EXIT_RETRIES = 3
_DONE_TAIL_LINES = 30
_DONE_TAIL_CHARS = 4000
# __NR_pidfd_open is 434 on all common modern Linux ABIs.
_SYS_PIDFD_OPEN = 434
_LINUX_PIDFD_SYSCALL_ARCHES = frozenset(
    {"x86_64", "amd64", "aarch64", "arm64", "armv7l", "riscv64", "ppc64le", "s390x"}
)


def _open_pidfd(pid: int) -> int | None:
    """Open a Linux pidfd via ``os.pidfd_open`` or ``SYS_pidfd_open`` fallback.

    Some CPython builds (e.g. python-build-standalone) omit ``os.pidfd_open``
    even on modern Linux kernels that support the syscall natively. Raises
    ``ProcessLookupError`` if *pid* is gone; returns ``None`` if unsupported.
    """
    pidfd_open = getattr(os, "pidfd_open", None)
    if callable(pidfd_open):
        try:
            return int(pidfd_open(pid, 0))
        except ProcessLookupError:
            raise
        except OSError, ValueError:
            return None
    if sys.platform != "linux" or platform.machine().lower() not in _LINUX_PIDFD_SYSCALL_ARCHES:
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        ctypes.set_errno(0)
        fd = int(libc.syscall(_SYS_PIDFD_OPEN, pid, 0))
    except OSError, AttributeError, ValueError:
        return None
    if fd >= 0:
        return fd
    err = ctypes.get_errno()
    if err == errno.ESRCH:
        raise ProcessLookupError(err, os.strerror(err))
    return None


async def _wait_pid_exit(pid: int) -> bool:
    """Wait for *pid* to exit using Linux pidfd when available.

    Returns ``True`` when the pidfd became readable (or the PID was already
    gone), or ``False`` when pidfd is unavailable so the caller falls back to
    periodic polling.
    """
    if pid <= 0:
        return False
    try:
        pidfd = _open_pidfd(pid)
    except ProcessLookupError:
        return True
    if pidfd is None:
        return False
    loop = asyncio.get_running_loop()
    exited: asyncio.Future[bool] = loop.create_future()

    def _on_readable() -> None:
        if not exited.done():
            exited.set_result(True)

    try:
        loop.add_reader(pidfd, _on_readable)
    except NotImplementedError, OSError, ValueError:
        with contextlib.suppress(OSError):
            os.close(pidfd)
        return False
    try:
        await exited
        return True
    finally:
        with contextlib.suppress(Exception):
            loop.remove_reader(pidfd)
        with contextlib.suppress(OSError):
            os.close(pidfd)


def _done_event(
    *,
    pid: int,
    command: str,
    exit_code: int,
    duration: float,
    timed_out: bool,
    tail: str,
) -> dict[str, Any]:
    return {
        "type": "event",
        "event": "bash_done",
        "pid": pid,
        "command": command,
        "exit_code": int(exit_code),
        "duration": float(duration),
        "timed_out": bool(timed_out),
        "tail": _truncate(tail, _DONE_TAIL_CHARS),
        "detached": True,
        "kind": "bash-detached",
    }


async def watch_detached_job(
    job_dir: Path,
    meta: dict[str, Any],
    *,
    on_event: Callable[[dict[str, Any]], None],
) -> None:
    """Wait for one detached job to finish and emit ``bash_done`` once."""
    pid = int(meta["pid"])
    command = str(meta.get("command", ""))
    started_at = float(meta.get("started_at") or time.time())
    pidfd_failed = False

    def _emit(event: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            on_event(event)

    def _emit_from_result(result: dict[str, Any] | None) -> None:
        _emit(
            _done_event(
                pid=pid,
                command=command,
                exit_code=int(result.get("exit_code", -1)) if result is not None else -1,
                duration=(
                    float(result.get("duration", 0.0)) if result is not None else max(0.0, time.time() - started_at)
                ),
                timed_out=bool(result.get("timed_out", False)) if result is not None else False,
                tail=DetachedJobRegistry.tail(job_dir, _DONE_TAIL_LINES),
            )
        )

    while True:
        try:
            result = DetachedJobRegistry.read_result(job_dir)
            if result is not None:
                _emit_from_result(result)
                return
            if not DetachedJobRegistry.is_alive(job_dir, meta):
                _emit_from_result(DetachedJobRegistry.read_result(job_dir))
                return
            if not pidfd_failed:
                waited = await _wait_pid_exit(pid)
                if waited:
                    for _ in range(_POST_EXIT_RETRIES):
                        result = DetachedJobRegistry.read_result(job_dir)
                        if result is not None:
                            _emit_from_result(result)
                            return
                        if not DetachedJobRegistry.is_alive(job_dir, meta):
                            await asyncio.sleep(_POST_EXIT_POLL_S)
                        else:
                            # Supervisor exited (e.g. SIGKILL) while child is still alive;
                            # fall back to polling until child finishes or result appears.
                            pidfd_failed = True
                            break
                    if not pidfd_failed:
                        _emit_from_result(DetachedJobRegistry.read_result(job_dir))
                        return
                else:
                    pidfd_failed = True
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Detached watcher poll failed for pid %s", pid, exc_info=True)
        await asyncio.sleep(_MAX_POLL_S)


class DetachedJobWatchers:
    """Owns per-pid watcher tasks for one host session; at most one per pid."""

    def __init__(
        self,
        registry: DetachedJobRegistry,
        on_event: Callable[[dict[str, Any]], None],
        *,
        session_id: str | None = None,
    ) -> None:
        self._registry = registry
        self._on_event = on_event
        self._session_id = session_id
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._reserved: set[int] = set()
        self._suppressed: set[int] = set()
        self._adopted = False
        self._lock = threading.Lock()

    def set_session_id(self, session_id: str | None) -> None:
        """Update the session filter used by adoption; cancel watchers if it changed."""
        changed = session_id != self._session_id
        self._session_id = session_id
        if changed:
            self.cancel_all()
        else:
            self._adopted = False

    def suppress(self, pid: int) -> None:
        """Silence watcher events for a pid the caller is already awaiting.

        No-op when no watcher is reserved for the pid, so a stale entry can
        never suppress events if the OS later reuses the pid.
        """
        with self._lock:
            if int(pid) in self._reserved:
                self._suppressed.add(int(pid))

    def _emit(self, event: dict[str, Any]) -> None:
        with self._lock:
            suppressed = int(event.get("pid", -1)) in self._suppressed
        if not suppressed:
            self._on_event(event)

    def ensure_adopted(self) -> None:
        if not self._adopted:
            self.adopt()

    def adopt(self) -> None:
        """Start watchers for detached jobs still running in the registry."""
        try:
            entries = self._registry.running_detached(session_id=self._session_id)
        except Exception:
            logger.debug("Detached watcher adoption scan failed", exc_info=True)
            return
        for job_dir, meta in entries:
            self.watch(job_dir, meta)
        self._adopted = True

    def watch(
        self,
        job_dir: Path,
        meta: dict[str, Any],
    ) -> bool:
        """Schedule a watcher for one job unless one already exists. Return True if new."""
        try:
            pid = int(meta["pid"])
        except KeyError, TypeError, ValueError:
            return False
        with self._lock:
            if pid in self._reserved:
                return False
            self._reserved.add(pid)
        loop = self._host_loop()
        if loop is None or loop.is_closed():
            with self._lock:
                self._reserved.discard(pid)
            return False

        def _create() -> None:
            with self._lock:
                if pid not in self._reserved:  # cancelled before this callback ran
                    return
            try:
                task = loop.create_task(watch_detached_job(job_dir, meta, on_event=self._emit))
            except Exception:
                logger.debug("Detached watcher task create failed", exc_info=True)
                with self._lock:
                    self._reserved.discard(pid)
                return
            with self._lock:
                self._tasks[pid] = task
            task.add_done_callback(lambda _t, p=pid: self._forget(p))

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            _create()
        else:
            try:
                loop.call_soon_threadsafe(_create)
            except RuntimeError:
                with self._lock:
                    self._reserved.discard(pid)
                return False
        return True

    def _forget(self, pid: int) -> None:
        with self._lock:
            self._tasks.pop(pid, None)
            self._reserved.discard(pid)
            self._suppressed.discard(pid)

    def cancel_all(self) -> None:
        """Cancel every watcher without signalling the detached jobs themselves."""
        with self._lock:
            tasks = list(self._tasks.values())
            self._tasks.clear()
            self._reserved.clear()
            self._suppressed.clear()
            self._adopted = False
        for task in tasks:
            if task.done():
                continue
            loop = task.get_loop()
            if loop.is_closed():
                continue
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

    @staticmethod
    def _host_loop() -> asyncio.AbstractEventLoop | None:
        try:
            return asyncio.get_running_loop()
        except RuntimeError:
            pass
        try:
            from quartz.asyncbridge import get_kernel_bridge

            return get_kernel_bridge().loop
        except Exception:
            logger.debug("No host loop available for detached watcher", exc_info=True)
            return None
