"""Host-side watchers for detached bash jobs.

A detached supervisor outlives its session and writes ``result.json`` on
exit, but nothing wakes the agent for that write. One asyncio task per
detached pid polls ``result.json`` cheaply (at most once a second) and
reports through the same ``on_event`` callback tracked jobs use:

- ``bash_done``: same shape as tracked completion (``type``/``event``/
  ``pid``/``command``/``exit_code``/``duration``/``timed_out``/``tail``),
  plus ``detached: True``. ``pid`` is the supervisor pid from ``meta.json``.
- ``bash_tick``: while running, every ``check_every`` seconds (when set):
  ``type``/``event``/``pid``/``command``/``elapsed``/``elapsed_s``/``kind``/
  ``tail`` (small: last 3 lines, 1000 chars)/``detached``/``check_every``.
  A tick whose tail is identical to the last emitted tick tail is suppressed,
  so unchanged output does not wake the agent again on every interval.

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
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quartz.kernel.detached_jobs import DetachedJobRegistry, normalize_check_every
from quartz.kernel.helpers import _truncate

logger = logging.getLogger(__name__)

__all__ = ["DetachedJobWatchers", "watch_detached_job"]

_MAX_POLL_S = 1.0
_MIN_POLL_S = 0.05
_DONE_TAIL_LINES = 30
_DONE_TAIL_CHARS = 4000
_TICK_TAIL_LINES = 3
_TICK_TAIL_CHARS = 1000


def _tail_lines(output: str, lines: int) -> str:
    if lines <= 0:
        return ""
    return "".join(output.splitlines(keepends=True)[-lines:])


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


def _tick_event(
    *,
    pid: int,
    command: str,
    elapsed_s: float,
    tail: str,
    check_every: float,
) -> dict[str, Any]:
    elapsed = round(float(elapsed_s), 3)
    return {
        "type": "event",
        "event": "bash_tick",
        "pid": pid,
        "command": command,
        "elapsed": elapsed,
        "elapsed_s": elapsed,
        "tail": _truncate(tail, _TICK_TAIL_CHARS),
        "detached": True,
        "kind": "bash-detached",
        "check_every": float(check_every),
    }


async def watch_detached_job(
    job_dir: Path,
    meta: dict[str, Any],
    *,
    on_event: Callable[[dict[str, Any]], None],
    check_every: float | None = None,
) -> None:
    """Poll one detached job until it finishes; emit done once, ticks per changed tail."""
    pid = int(meta["pid"])
    command = str(meta.get("command", ""))
    started_at = float(meta.get("started_at") or time.time())
    interval = normalize_check_every(
        check_every if check_every is not None else meta.get("check_every")
    )
    poll_s = max(_MIN_POLL_S, min(_MAX_POLL_S, interval)) if interval else _MAX_POLL_S
    next_tick_at = time.monotonic() + interval if interval else None
    last_tick_tail: str | None = None

    def _emit(event: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            on_event(event)

    while True:
        try:
            result = DetachedJobRegistry.read_result(job_dir)
            if result is not None:
                _emit(
                    _done_event(
                        pid=pid,
                        command=command,
                        exit_code=int(result.get("exit_code", -1)),
                        duration=float(result.get("duration", 0.0)),
                        timed_out=bool(result.get("timed_out", False)),
                        tail=_tail_lines(
                            DetachedJobRegistry.output(job_dir), _DONE_TAIL_LINES
                        ),
                    )
                )
                return
            if not DetachedJobRegistry.is_alive(job_dir, meta):
                result = DetachedJobRegistry.read_result(job_dir)
                _emit(
                    _done_event(
                        pid=pid,
                        command=command,
                        exit_code=int(result.get("exit_code", -1)) if result is not None else -1,
                        duration=(
                            float(result.get("duration", 0.0))
                            if result is not None
                            else max(0.0, time.time() - started_at)
                        ),
                        timed_out=bool(result.get("timed_out", False)) if result is not None else False,
                        tail=_tail_lines(
                            DetachedJobRegistry.output(job_dir), _DONE_TAIL_LINES
                        ),
                    )
                )
                return
            now = time.monotonic()
            if interval is not None and next_tick_at is not None and now >= next_tick_at:
                tick_tail = _tail_lines(
                    DetachedJobRegistry.output(job_dir), _TICK_TAIL_LINES
                )
                if tick_tail != last_tick_tail:
                    last_tick_tail = tick_tail
                    _emit(
                        _tick_event(
                            pid=pid,
                            command=command,
                            elapsed_s=max(0.0, time.time() - started_at),
                            tail=tick_tail,
                            check_every=interval,
                        )
                    )
                next_tick_at = now + interval
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Detached watcher poll failed for pid %s", pid, exc_info=True)
        await asyncio.sleep(poll_s)


class DetachedJobWatchers:
    """Owns per-pid watcher tasks for one host session; at most one per pid."""

    def __init__(
        self,
        registry: DetachedJobRegistry,
        on_event: Callable[[dict[str, Any]], None],
    ) -> None:
        self._registry = registry
        self._on_event = on_event
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._reserved: set[int] = set()
        self._suppressed: set[int] = set()
        self._adopted = False
        self._lock = threading.Lock()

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
            entries = self._registry.running_detached()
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
        *,
        check_every: float | None = None,
    ) -> bool:
        """Schedule a watcher for one job unless one already exists. Return True if new."""
        try:
            pid = int(meta["pid"])
        except (KeyError, TypeError, ValueError):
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
        interval = normalize_check_every(
            check_every if check_every is not None else meta.get("check_every")
        )

        def _create() -> None:
            with self._lock:
                if pid not in self._reserved:  # cancelled before this callback ran
                    return
            try:
                task = loop.create_task(
                    watch_detached_job(job_dir, meta, on_event=self._emit, check_every=interval)
                )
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
