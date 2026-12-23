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
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from quartz.asyncbridge import AsyncBridge
from quartz.mcp.config import default_mcp_config_path, project_mcp_config_path

__all__ = [
    "SharedHostMCPPool",
    "aclose_shared_host_mcp_pool",
    "close_shared_host_mcp_pool",
    "get_shared_host_mcp_pool",
]

type _FileSig = tuple[str, bool, int, int]
type _ConfigSig = tuple[_FileSig, _FileSig | None]


def _file_signature(path: Path) -> _FileSig:
    """Return a lightweight ``(path, exists, mtime_ns, size)`` signature."""
    try:
        st = path.stat()
    except OSError:
        return (str(path), False, 0, 0)
    return (str(path), True, st.st_mtime_ns, st.st_size)


def _config_signature(effective_cwd: Path | None) -> _ConfigSig:
    """Return the signature covering global MCP config and optional project override."""
    global_path = default_mcp_config_path()
    global_sig = _file_signature(global_path)
    proj_sig: _FileSig | None = None
    if effective_cwd is not None:
        proj_path = project_mcp_config_path(effective_cwd)
        if proj_path != global_path:
            proj_sig = _file_signature(proj_path)
    return (global_sig, proj_sig)


def _scope_key(cwd: Path | None) -> tuple[str, Path | None]:
    """Return ``(cache_key, effective_cwd)`` for MCP config scoping.

    Folders without a project ``.quartz/mcp.json`` (or where it aliases the
    global config) collapse to the single ``"__global__"`` key so they share
    one ``MCPManager`` and one set of MCP server subprocesses.
    """
    if cwd is not None:
        resolved = cwd.resolve()
        proj_cfg = project_mcp_config_path(resolved)
        if proj_cfg != default_mcp_config_path() and proj_cfg.is_file():
            return (f"project:{resolved}", resolved)
    return ("__global__", None)


class SharedHostMCPPool:
    """Thread-safe pool sharing one host loop and cached ``MCPManager`` instances."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._managers: dict[str, Any] = {}
        self._signatures: dict[str, _ConfigSig] = {}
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
        sig = _config_signature(effective_cwd)
        stale: list[Any] = []
        with self._lock:
            if cwd is not None and key == "__global__":
                stale_proj_key = f"project:{cwd.resolve()}"
                old_proj = self._managers.pop(stale_proj_key, None)
                self._signatures.pop(stale_proj_key, None)
                if old_proj is not None:
                    stale.append(old_proj)

            mgr = self._managers.get(key)
            prev_sig = self._signatures.get(key)
            if mgr is None or prev_sig != sig:
                if mgr is not None:
                    stale.append(mgr)
                from quartz.mcp.client import MCPManager

                mgr = MCPManager(cwd=effective_cwd, on_image=on_image)
                self._managers[key] = mgr
                self._signatures[key] = sig
            bridge = self._bridge
        if stale:
            _schedule_close(stale, bridge)
        return mgr

    def manager_count(self) -> int:
        with self._lock:
            return len(self._managers)

    def close(self) -> None:
        with self._lock:
            managers = list(self._managers.values())
            self._managers.clear()
            self._signatures.clear()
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
            self._signatures.clear()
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


def _track_future(fut: Future[None]) -> None:
    with _CLOSING_LOCK:
        _CLOSING_FUTURES.add(fut)

    def _discard(done: Future[None]) -> None:
        with _CLOSING_LOCK:
            _CLOSING_FUTURES.discard(done)

    fut.add_done_callback(_discard)


def _schedule_close(managers: list[Any], bridge: AsyncBridge | None) -> None:
    """Close stale managers in the background without blocking or leaking tasks."""
    if not managers:
        return
    if bridge is not None and bridge.running:
        fut = asyncio.run_coroutine_threadsafe(_close_all(managers), bridge.loop)
        _track_future(fut)
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        with contextlib.suppress(Exception):
            asyncio.run(_close_all(managers))
        return
    task = loop.create_task(_close_all(managers))
    _CLOSING_TASKS.add(task)
    task.add_done_callback(_CLOSING_TASKS.discard)


_GLOBAL_POOL_LOCK = threading.Lock()
_GLOBAL_POOL: SharedHostMCPPool | None = None
_CLOSING_TASKS: set[asyncio.Task[None]] = set()
_CLOSING_FUTURES: set[Future[None]] = set()
_CLOSING_LOCK = threading.Lock()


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
