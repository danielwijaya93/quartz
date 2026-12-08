"""Background event-loop thread that synchronous host code calls into.

Wraps anyio's ``BlockingPortal``: one daemon thread, one loop, and a ``call`` /
``submit`` pair for sync callers. This replaces the hand-rolled
new_event_loop / ready-event / run_forever / call_soon_threadsafe plumbing that
each bridge used to carry, and makes a failed start raise instead of returning a
half-initialised loop.
"""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextlib
import threading
from collections.abc import Callable, Coroutine
from typing import Any

from anyio.from_thread import BlockingPortal, start_blocking_portal

__all__ = ["AsyncBridge", "close_kernel_bridge", "get_kernel_bridge", "run_on_loop"]

_JOIN_TIMEOUT_S = 2.0


class AsyncBridge:
    """A daemon thread running one asyncio loop that other threads can call into."""

    def __init__(self, name: str) -> None:
        self._name = name
        self._lock = threading.Lock()
        self._closed = False
        self._portal_cm: Any = start_blocking_portal(name=name)
        portal = self._portal_cm.__enter__()
        self._portal: BlockingPortal = portal
        try:
            self._thread = portal.call(threading.current_thread)
            self._loop = portal.call(asyncio.get_running_loop)
        except BaseException:
            self.close()
            raise

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        return self._loop

    @property
    def portal(self) -> BlockingPortal:
        return self._portal

    @property
    def running(self) -> bool:
        return not self._closed and self._loop.is_running() and not self._loop.is_closed()

    def is_loop_thread(self) -> bool:
        return threading.current_thread() is self._thread

    def submit(self, func: Callable[..., Any], *args: Any) -> concurrent.futures.Future[Any]:
        """Schedule ``func`` on the bridge loop and return without waiting."""
        return self._portal.start_task_soon(func, *args)

    def call(self, func: Callable[..., Any], *args: Any, timeout: float | None = None) -> Any:
        """Run ``func`` (sync or async) on the bridge loop and block for its result."""
        return self.submit(func, *args).result(timeout)

    def close(self, join_timeout: float = _JOIN_TIMEOUT_S) -> None:
        """Stop the loop, cancelling whatever is still running on it."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if not self.is_loop_thread():
            with contextlib.suppress(RuntimeError):
                self._portal.call(self._portal.stop, True)
            self._thread.join(timeout=join_timeout)
        if not self._thread.is_alive():
            # Thread is gone, so the context manager's final join returns at once.
            with contextlib.suppress(RuntimeError):
                self._portal_cm.__exit__(None, None, None)


def run_on_loop[T](
    loop: asyncio.AbstractEventLoop,
    coro: Coroutine[Any, Any, T],
    *,
    timeout: float | None = None,
) -> T:
    """Submit ``coro`` to a loop owned by someone else and wait for its result."""
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return fut.result(timeout=timeout)


_BRIDGE_LOCK = threading.Lock()
_BRIDGE: AsyncBridge | None = None


def get_kernel_bridge() -> AsyncBridge:
    """Return the process-wide background bridge shared by sync kernel callers."""
    global _BRIDGE
    with _BRIDGE_LOCK:
        if _BRIDGE is None or not _BRIDGE.running:
            _BRIDGE = AsyncBridge("quartz-kernel-io")
        return _BRIDGE


def close_kernel_bridge() -> None:
    """Stop the shared bridge cleanly on interpreter exit."""
    global _BRIDGE
    with _BRIDGE_LOCK:
        bridge, _BRIDGE = _BRIDGE, None
    if bridge is not None:
        bridge.close()


atexit.register(close_kernel_bridge)
