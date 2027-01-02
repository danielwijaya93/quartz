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
import json
import logging
import threading
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from quartz.asyncbridge import AsyncBridge
from quartz.mcp.config import default_mcp_config_path, project_mcp_config_path
from quartz.mcp.oauth import default_mcp_auth_path

logger = logging.getLogger(__name__)

__all__ = [
    "SharedHostMCPPool",
    "aclose_shared_host_mcp_pool",
    "close_shared_host_mcp_pool",
    "get_shared_host_mcp_pool",
]

type _FileSig = tuple[str, bool, int, int, int]
type _ConfigSig = tuple[_FileSig, _FileSig | None, _FileSig]


def _file_signature(path: Path) -> _FileSig:
    """Return a lightweight ``(path, exists, ino, mtime_ns, size)`` signature."""
    try:
        st = path.stat()
    except OSError:
        return (str(path), False, 0, 0, 0)
    return (str(path), True, st.st_ino, st.st_mtime_ns, st.st_size)


def _is_valid_json_dict(path: Path) -> bool:
    """Return True when ``path`` is absent or parses as a valid MCP config object."""
    if not path.is_file():
        return True
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        logger.warning("Ignoring malformed MCP config %s while keeping cached manager: %s", path, exc)
        return False
    if not isinstance(data, dict):
        logger.warning(
            "Ignoring MCP config %s (expected JSON object, got %s) while keeping cached manager",
            path,
            type(data).__name__,
        )
        return False
    if "mcpServers" in data and not isinstance(data["mcpServers"], dict):
        logger.warning(
            "Ignoring MCP config %s (expected 'mcpServers' object, got %s) while keeping cached manager",
            path,
            type(data["mcpServers"]).__name__,
        )
        return False
    return True


def _configs_valid(effective_cwd: Path | None) -> bool:
    """Validate global and optional project config files before evicting a healthy manager."""
    global_path = default_mcp_config_path()
    if not _is_valid_json_dict(global_path):
        return False
    if effective_cwd is not None:
        proj_path = project_mcp_config_path(effective_cwd)
        if proj_path != global_path and not _is_valid_json_dict(proj_path):
            return False
    return True


def _config_signature(effective_cwd: Path | None) -> _ConfigSig:
    """Return the signature covering global MCP config, optional project override, and OAuth token store."""
    global_path = default_mcp_config_path()
    global_sig = _file_signature(global_path)
    proj_sig: _FileSig | None = None
    if effective_cwd is not None:
        proj_path = project_mcp_config_path(effective_cwd)
        if proj_path != global_path:
            proj_sig = _file_signature(proj_path)
    auth_sig = _file_signature(default_mcp_auth_path())
    return (global_sig, proj_sig, auth_sig)


def _scope_key_resolved(resolved_cwd: Path | None) -> tuple[str, Path | None]:
    """Return ``(cache_key, effective_cwd)`` for MCP config scoping using an already-resolved cwd."""
    if resolved_cwd is not None:
        proj_cfg = project_mcp_config_path(resolved_cwd)
        if proj_cfg != default_mcp_config_path() and proj_cfg.is_file():
            return (f"project:{resolved_cwd}", resolved_cwd)
    return ("__global__", None)


def _scope_key(cwd: Path | None) -> tuple[str, Path | None]:
    """Return ``(cache_key, effective_cwd)`` for MCP config scoping.

    Folders without a project ``.quartz/mcp.json`` (or where it aliases the
    global config) collapse to the single ``"__global__"`` key so they share
    one ``MCPManager`` and one set of MCP server subprocesses.
    """
    return _scope_key_resolved(cwd.resolve() if cwd is not None else None)


class SharedHostMCPPool:
    """Thread-safe pool sharing one host loop and cached ``MCPManager`` instances."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._managers: dict[str, Any] = {}
        self._signatures: dict[str, _ConfigSig] = {}
        self._retiring: list[Any] = []
        self._bridge: AsyncBridge | None = None

    def ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._bridge is None or not self._bridge.running:
                self._bridge = AsyncBridge("quartz-shared-host-mcp")
            return self._bridge.loop

    def _set_manager_on_image(
        self,
        mgr: Any,
        on_image: Callable[[dict[str, str]], None] | None,
    ) -> None:
        if on_image is None:
            return
        set_cb = getattr(mgr, "set_on_image", None)
        if callable(set_cb):
            set_cb(on_image)

    def get_manager(
        self,
        cwd: Path | None,
        *,
        on_image: Callable[[dict[str, str]], None] | None = None,
    ) -> Any:
        # Resolve paths, stat files, and validate JSON strictly outside self._lock.
        resolved_cwd = cwd.resolve() if cwd is not None else None
        key, effective_cwd = _scope_key_resolved(resolved_cwd)
        sig = _config_signature(effective_cwd)
        stale_proj_key = f"project:{resolved_cwd}" if resolved_cwd is not None and key == "__global__" else None

        stale: list[Any] = []
        to_close: list[Any] = []
        bridge: AsyncBridge | None = None
        mgr: Any = None
        need_refresh = False

        with self._lock:
            if stale_proj_key is not None:
                old_proj = self._managers.pop(stale_proj_key, None)
                self._signatures.pop(stale_proj_key, None)
                if old_proj is not None:
                    stale.append(old_proj)
            existing = self._managers.get(key)
            prev_sig = self._signatures.get(key)
            if existing is not None and prev_sig == sig:
                self._set_manager_on_image(existing, on_image)
                mgr = existing
            else:
                need_refresh = True
                need_validate = existing is not None
            bridge = self._bridge
            if self._retiring:
                self._retiring = [m for m in self._retiring if not getattr(m, "is_closed", False)]
            to_close = self._retire_or_collect_locked(stale)

        if not need_refresh:
            if to_close:
                _schedule_close(to_close, bridge)
            return mgr

        if not need_refresh:
            if to_close:
                _schedule_close(to_close, bridge)
            return mgr

        # Serialize slow-path refreshes so a stale sig can never evict a newer manager,
        # while keeping stat()/resolve()/json.loads() outside self._lock.
        stale2: list[Any] = []
        with self._refresh_lock:
            fresh_sig = _config_signature(effective_cwd)
            with self._lock:
                cur_mgr = self._managers.get(key)
                cur_sig = self._signatures.get(key)
                if cur_mgr is not None and cur_sig == fresh_sig:
                    self._set_manager_on_image(cur_mgr, on_image)
                    mgr = cur_mgr
                    do_swap = False
                else:
                    do_swap = True
                    need_validate = cur_mgr is not None

            if do_swap:
                valid = _configs_valid(effective_cwd) if need_validate else True
                new_mgr: Any = None
                if valid:
                    from quartz.mcp.client import MCPManager

                    new_mgr = MCPManager(cwd=effective_cwd, on_image=on_image)
                with self._lock:
                    cur_mgr = self._managers.get(key)
                    if cur_mgr is not None and not valid:
                        self._set_manager_on_image(cur_mgr, on_image)
                        mgr = cur_mgr
                    else:
                        if cur_mgr is not None:
                            stale2.append(cur_mgr)
                        if new_mgr is None:
                            from quartz.mcp.client import MCPManager

                            new_mgr = MCPManager(cwd=effective_cwd, on_image=on_image)
                        self._managers[key] = new_mgr
                        self._signatures[key] = fresh_sig
                        mgr = new_mgr
                    bridge = self._bridge
                    to_close.extend(self._retire_or_collect_locked(stale2))

        if to_close:
            _schedule_close(to_close, bridge)
        return mgr

    def _retire_or_collect_locked(self, stale: list[Any]) -> list[Any]:
        """Retire busy managers gracefully; return idle ones to close immediately."""
        to_close: list[Any] = []
        for mgr in stale:
            request_retire = getattr(mgr, "request_retire", None)
            if callable(request_retire) and not request_retire():
                self._retiring.append(mgr)
            else:
                to_close.append(mgr)
        return to_close

    def _drain_all(self) -> tuple[list[Any], AsyncBridge | None]:
        with self._lock:
            seen: set[int] = set()
            managers: list[Any] = []
            for mgr in (*self._managers.values(), *self._retiring):
                if id(mgr) not in seen:
                    seen.add(id(mgr))
                    managers.append(mgr)
            self._managers.clear()
            self._signatures.clear()
            self._retiring.clear()
            bridge, self._bridge = self._bridge, None
            return managers, bridge

    def manager_count(self) -> int:
        with self._lock:
            return len(self._managers)

    def close(self) -> None:
        managers, bridge = self._drain_all()
        if managers:
            current_loop = _running_loop_or_none()
            for target_loop, group in _group_by_target_loop(managers, bridge):
                _close_group_sync(group, target_loop, current_loop)
        if bridge is not None:
            bridge.close()

    async def aclose(self) -> None:
        managers, bridge = self._drain_all()
        if managers:
            current_loop = asyncio.get_running_loop()
            for target_loop, group in _group_by_target_loop(managers, bridge):
                if target_loop is not None and target_loop is not current_loop:
                    with contextlib.suppress(TimeoutError, RuntimeError, Exception):
                        fut = asyncio.run_coroutine_threadsafe(_close_all(group), target_loop)
                        await asyncio.wait_for(asyncio.wrap_future(fut), timeout=5.0)
                else:
                    with contextlib.suppress(TimeoutError, Exception):
                        await asyncio.wait_for(_close_all(group), timeout=5.0)
        if bridge is not None:
            bridge.close()


async def _close_all(managers: list[Any]) -> None:
    await asyncio.gather(*(mgr.close() for mgr in managers), return_exceptions=True)


def _running_loop_or_none() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _target_loop(mgr: Any, bridge: AsyncBridge | None) -> asyncio.AbstractEventLoop | None:
    owner = getattr(mgr, "owner_loop", None)
    if owner is not None and not owner.is_closed() and owner.is_running():
        return owner
    if bridge is not None and bridge.running and not bridge.loop.is_closed():
        return bridge.loop
    return None


def _group_by_target_loop(
    managers: list[Any],
    bridge: AsyncBridge | None,
) -> list[tuple[asyncio.AbstractEventLoop | None, list[Any]]]:
    groups: dict[asyncio.AbstractEventLoop | None, list[Any]] = defaultdict(list)
    for mgr in managers:
        groups[_target_loop(mgr, bridge)].append(mgr)
    return list(groups.items())


def _close_group_sync(
    group: list[Any],
    target_loop: asyncio.AbstractEventLoop | None,
    current_loop: asyncio.AbstractEventLoop | None,
) -> None:
    if target_loop is not None and target_loop is not current_loop:
        with contextlib.suppress(TimeoutError, RuntimeError, Exception):
            fut = asyncio.run_coroutine_threadsafe(_close_all(group), target_loop)
            fut.result(timeout=5.0)
        return
    if current_loop is not None:
        task = current_loop.create_task(_close_all(group))
        _CLOSING_TASKS.add(task)
        task.add_done_callback(_CLOSING_TASKS.discard)
        return
    with contextlib.suppress(Exception):
        asyncio.run(_close_all(group))


def _track_future(fut: Future[None]) -> None:
    with _CLOSING_LOCK:
        _CLOSING_FUTURES.add(fut)

    def _discard(done: Future[None]) -> None:
        with _CLOSING_LOCK:
            _CLOSING_FUTURES.discard(done)

    fut.add_done_callback(_discard)


def _schedule_close(managers: list[Any], bridge: AsyncBridge | None) -> None:
    """Close stale managers on their owning event loops without blocking or leaking tasks."""
    if not managers:
        return
    current_loop = _running_loop_or_none()
    for target_loop, group in _group_by_target_loop(managers, bridge):
        if target_loop is not None and target_loop is not current_loop:
            try:
                fut = asyncio.run_coroutine_threadsafe(_close_all(group), target_loop)
            except RuntimeError:
                _schedule_on_fallback(group, current_loop)
            else:
                _track_future(fut)
            continue
        _schedule_on_fallback(group, current_loop)


def _schedule_on_fallback(
    group: list[Any],
    current_loop: asyncio.AbstractEventLoop | None,
) -> None:
    if current_loop is not None:
        task = current_loop.create_task(_close_all(group))
        _CLOSING_TASKS.add(task)
        task.add_done_callback(_CLOSING_TASKS.discard)
        return
    with contextlib.suppress(Exception):
        asyncio.run(_close_all(group))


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
