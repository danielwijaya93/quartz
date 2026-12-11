"""Background event-loop thread that synchronous host code calls into.

Pure-stdlib daemon thread running one asyncio event loop with ``call`` / ``submit``
helpers for sync callers. Zero external dependencies.
"""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextlib
import inspect
import threading
from collections.abc import Callable, Coroutine
from typing import Any

__all__ = ["AsyncBridge", "close_kernel_bridge", "get_kernel_bridge", "run_on_loop"]

_JOIN_TIMEOUT_S = 2.0


class AsyncBridge:
    """A daemon thread running one asyncio loop that other threads can call into."""

    def __init__(self, name: str) -> None:
        self._name = name
        self._lock = threading.Lock()
        self._closed = False
        ready = threading.Event()
        start_error: list[BaseException] = []
        loop_holder: list[asyncio.AbstractEventLoop] = []

        def _run() -> None:
            try:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop_holder.append(loop)
                loop.call_soon(ready.set)
                loop.run_forever()
            except BaseException as exc:
                start_error.append(exc)
                ready.set()
            finally:
                if loop_holder:
                    loop = loop_holder[0]
                    with contextlib.suppress(Exception):
                        pending = asyncio.all_tasks(loop)
                        for task in pending:
                            task.cancel()
                        if pending:
                            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                        loop.run_until_complete(loop.shutdown_asyncgens())
                    with contextlib.suppress(Exception):
                        loop.close()

        self._thread = threading.Thread(target=_run, name=name, daemon=True)
        self._thread.start()
        ready.wait()
        if start_error:
            raise start_error[0]
        if not loop_holder:
            raise RuntimeError(f"Failed to start AsyncBridge loop {name!r}")
        self._loop = loop_holder[0]

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        return self._loop

    @property
    def running(self) -> bool:
        return not self._closed and self._loop.is_running() and not self._loop.is_closed()

    def is_loop_thread(self) -> bool:
        return threading.current_thread() is self._thread

    def submit(self, func: Callable[..., Any], *args: Any) -> concurrent.futures.Future[Any]:
        """Schedule ``func`` (sync or async) on the bridge loop and return without waiting."""

        async def _invoke() -> Any:
            res = func(*args)
            if inspect.isawaitable(res):
                return await res
            return res

        return asyncio.run_coroutine_threadsafe(_invoke(), self._loop)

    def call(self, func: Callable[..., Any], *args: Any, timeout: float | None = None) -> Any:
        """Run ``func`` (sync or async) on the bridge loop and block for its result."""
        return self.submit(func, *args).result(timeout)

    def close(self, join_timeout: float = _JOIN_TIMEOUT_S) -> None:
        """Stop the loop, cancelling whatever is still running on it."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if not self.is_loop_thread() and self._loop.is_running():
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=join_timeout)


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
