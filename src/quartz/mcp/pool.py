"""Process-wide shared host MCP pool.

Instead of spawning a separate ``MCPManager``, separate MCP child processes
(50–200 MB each), and a separate asyncio daemon thread per session, all sessions
share:
  * ONE background event loop thread.
  * ONE global ``MCPManager`` for every folder that has no project-local
    ``.quartz/mcp.json`` override.
  * ONE cached ``MCPManager`` per project folder that *does* define a
    project-local ``.quartz/mcp.json``.

Closing an individual ``KernelClient`` leaves the pool warm for other sessions;
``close_shared_host_mcp_pool()`` tears everything down at exit.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quartz.asyncbridge import AsyncBridge

__all__ = [
    "SharedHostMCPPool",
    "aclose_shared_host_mcp_pool",
    "close_shared_host_mcp_pool",
    "get_shared_host_mcp_pool",
]


def _scope_key(cwd: Path | None) -> tuple[str, Path | None]:
    """Return ``(cache_key, effective_cwd)`` for MCP config scoping.

    Folders without a project ``.quartz/mcp.json`` all collapse to the
    single ``"__global__"`` key so they share one ``MCPManager`` and one set of
    MCP server subprocesses.
    """
    if cwd is not None:
        resolved = cwd.resolve()
        proj_cfg = resolved / ".quartz" / "mcp.json"
        if proj_cfg.is_file():
            return (f"project:{resolved}", resolved)
    return ("__global__", None)


class SharedHostMCPPool:
    """Thread-safe pool sharing one host loop and cached ``MCPManager`` instances."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._managers: dict[str, Any] = {}
        self._bridge: AsyncBridge | None = None

    def ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._bridge is None or not self._bridge.running:
                self._bridge = AsyncBridge("quartz-shared-host-mcp")
            return self._bridge.loop

    def get_manager(
        self,
        cwd: Path | None,
        *,
        on_image: Callable[[dict[str, str]], None] | None = None,
    ) -> Any:
        key, effective_cwd = _scope_key(cwd)
        with self._lock:
            mgr = self._managers.get(key)
            if mgr is None:
                from quartz.mcp.client import MCPManager

                mgr = MCPManager(cwd=effective_cwd, on_image=on_image)
                self._managers[key] = mgr
            return mgr

    def manager_count(self) -> int:
        with self._lock:
            return len(self._managers)

    def close(self) -> None:
        with self._lock:
            managers = list(self._managers.values())
            self._managers.clear()
            bridge, self._bridge = self._bridge, None
        if managers:
            if bridge is not None and bridge.running and not bridge.is_loop_thread():
                with contextlib.suppress(Exception):
                    bridge.call(lambda: _close_all(managers), timeout=5.0)
            else:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    with contextlib.suppress(Exception):
                        asyncio.run(_close_all(managers))
                else:
                    task = loop.create_task(_close_all(managers))
                    _CLOSING_TASKS.add(task)
                    task.add_done_callback(_CLOSING_TASKS.discard)
        if bridge is not None:
            bridge.close()

    async def aclose(self) -> None:
        with self._lock:
            managers = list(self._managers.values())
            self._managers.clear()
            bridge, self._bridge = self._bridge, None
        if managers:
            if bridge is not None and bridge.running and not bridge.is_loop_thread():
                with contextlib.suppress(TimeoutError, Exception):
                    fut = asyncio.run_coroutine_threadsafe(_close_all(managers), bridge.loop)
                    await asyncio.wait_for(asyncio.wrap_future(fut), timeout=5.0)
            else:
                await _close_all(managers)
        if bridge is not None:
            bridge.close()


async def _close_all(managers: list[Any]) -> None:
    await asyncio.gather(*(mgr.close() for mgr in managers), return_exceptions=True)


_GLOBAL_POOL_LOCK = threading.Lock()
_GLOBAL_POOL: SharedHostMCPPool | None = None
_CLOSING_TASKS: set[asyncio.Task[None]] = set()


def get_shared_host_mcp_pool() -> SharedHostMCPPool:
    global _GLOBAL_POOL
    with _GLOBAL_POOL_LOCK:
        if _GLOBAL_POOL is None:
            _GLOBAL_POOL = SharedHostMCPPool()
        return _GLOBAL_POOL


def close_shared_host_mcp_pool() -> None:
    global _GLOBAL_POOL
    with _GLOBAL_POOL_LOCK:
        pool, _GLOBAL_POOL = _GLOBAL_POOL, None
    if pool is not None:
        pool.close()


async def aclose_shared_host_mcp_pool() -> None:
    global _GLOBAL_POOL
    with _GLOBAL_POOL_LOCK:
        pool, _GLOBAL_POOL = _GLOBAL_POOL, None
    if pool is not None:
        await pool.aclose()
