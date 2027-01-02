"""Host-side MCP and background bash RPC handler."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
import logging
import threading
from collections.abc import Callable, Coroutine, Mapping
from pathlib import Path
from typing import Any

from quartz.kernel.types import DEFAULT_BASH_TIMEOUT_S

logger = logging.getLogger(__name__)

__all__ = ["_HOST_IMAGE_SINK", "HostRpcHandler"]

_HOST_IMAGE_SINK: contextvars.ContextVar[list[dict[str, str]] | None] = contextvars.ContextVar(
    "quartz_host_image_sink", default=None
)


class HostRpcHandler:
    """Handles host-side MCP tool calls and background bash commands."""

    def __init__(
        self,
        *,
        cwd: Path,
        shared_host_mcp: bool = False,
        bash_manager: Any | None = None,
        cron_manager: Any | None = None,
        allowed_mcps: set[str] | None = None,
    ) -> None:
        self.cwd = cwd
        self._inflight: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Task[Any]]] = {}
        self._cancel_lock = threading.Lock()
        self.shared_host_mcp = shared_host_mcp
        self._host_mcp: Any = None
        self.bash_manager: Any | None = bash_manager
        self.cron_manager: Any | None = cron_manager
        self.allowed_mcps: set[str] | None = set(allowed_mcps) if allowed_mcps is not None else None
        self._todo_handler: Callable[[Any], Any] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._owner_loop: asyncio.AbstractEventLoop | None = None
        self._server_cache: (
            tuple[
                int,
                tuple[tuple[int, int, int] | None, tuple[int, int, int] | None],
                frozenset[str] | None,
                list[str],
            ]
            | None
        ) = None

    def set_todo_handler(self, handler: Callable[[Any], Any] | None) -> None:
        self._todo_handler = handler

    @staticmethod
    def _dispatch_host_image(img: dict[str, str]) -> None:
        sink = _HOST_IMAGE_SINK.get()
        if sink is not None:
            sink.append(img)

    def get_host_mcp(self) -> Any:
        if self.shared_host_mcp:
            from quartz.mcp.pool import get_shared_host_mcp_pool

            return get_shared_host_mcp_pool().get_manager(self.cwd, on_image=self._dispatch_host_image)
        if self._host_mcp is None:
            from quartz.mcp.client import MCPManager

            self._host_mcp = MCPManager(cwd=self.cwd, on_image=self._dispatch_host_image)
        return self._host_mcp

    def cancel_request(self, req_id: str) -> None:
        if not req_id:
            return
        with self._cancel_lock:
            entry = self._inflight.get(req_id)
        if entry is not None:
            loop, task = entry
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(task.cancel)

    def cancel_all(self) -> None:
        with self._cancel_lock:
            entries = list(self._inflight.values())
        for loop, task in entries:
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(task.cancel)

    def _mcp_config_mtimes(self) -> tuple[tuple[int, int, int] | None, tuple[int, int, int] | None]:
        from quartz.mcp.config import default_mcp_config_path, project_mcp_config_path

        def _sig(p: Path) -> tuple[int, int, int] | None:
            try:
                st = p.stat()
                return (st.st_ino, st.st_mtime_ns, st.st_size)
            except OSError:
                return None

        return (
            _sig(default_mcp_config_path()),
            _sig(project_mcp_config_path(self.cwd)),
        )

    def _invalidate_server_cache(self) -> None:
        self._server_cache = None

    def _list_allowed_mcp_servers_for(self, mgr: Any) -> list[str]:
        mtimes = self._mcp_config_mtimes()
        allowed_key = frozenset(self.allowed_mcps) if self.allowed_mcps is not None else None
        mgr_id = id(mgr)
        cached = self._server_cache
        if cached is not None and cached[0] == mgr_id and cached[1] == mtimes and cached[2] == allowed_key:
            return list(cached[3])
        servers = list(self._filter_mcp_servers(mgr.list_servers()))
        self._server_cache = (mgr_id, mtimes, allowed_key, servers)
        return list(servers)

    def list_allowed_mcp_servers(self) -> list[str]:
        return self._list_allowed_mcp_servers_for(self.get_host_mcp())

    async def _handle_history_rpc(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        from quartz.kernel.history import list_sessions, read_session, search_history

        if method == "history.list_sessions":
            limit = int(params.get("limit", 20))
            offset = int(params.get("offset", 0))
            cwd = params.get("cwd")
            sessions = await asyncio.to_thread(
                list_sessions,
                limit=limit,
                offset=offset,
                cwd=str(cwd) if cwd is not None else None,
            )
            return {"sessions": sessions}
        if method == "history.search":
            query = str(params.get("query") or "")
            limit = int(params.get("limit", 10))
            results = await asyncio.to_thread(search_history, query, limit=limit)
            return {"results": results}
        if method == "history.read_session":
            session_id = str(params.get("session_id") or "")
            limit = int(params.get("limit", 40))
            offset = int(params.get("offset", 0))
            return await asyncio.to_thread(read_session, session_id, limit=limit, offset=offset)
        raise ValueError(f"Unknown history RPC method: {method!r}")

    async def _handle_todo_rpc(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if method != "todo.update":
            raise ValueError(f"Unknown todo RPC method: {method!r}")
        if self._todo_handler is None:
            raise RuntimeError("Todo handler is not configured")
        res = self._todo_handler(params.get("todos"))
        if inspect.isawaitable(res):
            res = await res
        return res if isinstance(res, dict) else {"message": str(res)}

    async def _handle_bash_rpc(self, method: str, params: Mapping[str, Any]) -> Any:
        bm = self.bash_manager
        if bm is None:
            raise RuntimeError("Host bash manager is not configured")
        if method == "bash.start":
            raw_env = params.get("extra_env")
            extra_env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, Mapping) else None
            raw_detach = params.get("detach")
            return bm.start_bash(
                str(params.get("command", "")),
                timeout=params.get("timeout", DEFAULT_BASH_TIMEOUT_S),
                timeout_unset=bool(params.get("timeout_unset", False)),
                blocking=bool(params.get("blocking", False)),
                cell_id=params.get("cell_id"),
                cwd=params.get("cwd"),
                extra_env=extra_env,
                detach=None if raw_detach is None else bool(raw_detach),
            )
        if method == "bash.wait":
            return await bm.wait_job(int(params["pid"]))
        if method == "bash.poll":
            return bm.poll_job(int(params["pid"]))
        if method == "bash.tail":
            found, tail = bm.tail_job(int(params["pid"]), int(params.get("n", 50)))
            return {"found": found, "tail": tail}
        if method == "bash.output":
            found, output = bm.output_job(int(params["pid"]))
            return {"found": found, "output": output}
        if method == "bash.jobs":
            return {"jobs": bm.running_jobs()}
        if method == "bash.kill":
            killed = bm.kill_job(
                int(params["pid"]),
                sig=int(params.get("sig", 15)),
                grace=float(params.get("grace", 5.0)),
            )
            return {"killed": killed}
        raise ValueError(f"Unknown bash host RPC method: {method!r}")

    async def _handle_cron_rpc(self, method: str, params: Mapping[str, Any]) -> Any:
        cm = self.cron_manager
        if cm is None:
            raise RuntimeError("Host cron manager is not configured")
        if method == "cron.add":
            return cm.add(
                str(params.get("schedule", "")),
                str(params.get("prompt", "")),
                max_runs=params.get("max_runs"),
                once=bool(params.get("once", False)),
            )
        if method == "cron.list":
            return {"jobs": cm.list_jobs()}
        if method == "cron.cancel":
            return {"cancelled": cm.cancel(str(params.get("id", "")))}
        raise ValueError(f"Unknown cron host RPC method: {method!r}")

    async def handle_request(
        self,
        msg: Mapping[str, Any],
        write_frame: Callable[[dict[str, Any]], None],
    ) -> None:
        req_id = str(msg.get("id") or "")
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        self._owner_loop = loop
        if req_id and task is not None:
            with self._cancel_lock:
                self._inflight[req_id] = (loop, task)
        try:
            await self._dispatch_request(req_id, msg, write_frame)
        finally:
            if req_id:
                with self._cancel_lock:
                    self._inflight.pop(req_id, None)

    async def _dispatch_request(
        self,
        req_id: str,
        msg: Mapping[str, Any],
        write_frame: Callable[[dict[str, Any]], None],
    ) -> None:
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}
        if method.startswith(("bash.", "cron.", "history.", "todo.")):
            try:
                if method.startswith("bash."):
                    result = await self._handle_bash_rpc(method, params)
                elif method.startswith("cron."):
                    result = await self._handle_cron_rpc(method, params)
                elif method.startswith("history."):
                    result = await self._handle_history_rpc(method, params)
                else:
                    result = await self._handle_todo_rpc(method, params)
                write_frame({"type": "host_response", "id": req_id, "ok": True, "result": result})
            except Exception as exc:
                write_frame(
                    {
                        "type": "host_response",
                        "id": req_id,
                        "ok": False,
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    }
                )
            return
        from quartz.mcp.client import _IMAGE_CALLBACK

        mgr = self.get_host_mcp()
        images: list[dict[str, str]] = []
        token = _HOST_IMAGE_SINK.set(images)
        cb_token = _IMAGE_CALLBACK.set(self._dispatch_host_image)
        try:
            if method == "mcp.list_tools":
                req_server = params.get("server")
                if (
                    self.allowed_mcps is not None
                    and req_server is not None
                    and str(req_server) not in self.allowed_mcps
                ):
                    raise PermissionError(f"MCP server {req_server!r} is not allowed for this session")
                result = await mgr.list_tools(
                    server=req_server,
                    refresh=bool(params.get("refresh", False)),
                )
                result = self._filter_mcp_results(result)
            elif method == "mcp.search_tools":
                result = await mgr.search_tools(
                    query=str(params.get("query", "")),
                    limit=int(params.get("limit", 20)),
                    refresh=bool(params.get("refresh", False)),
                )
                result = self._filter_mcp_results(result)
            elif method == "mcp.call_tool":
                server_name = str(params.get("server", ""))
                if self.allowed_mcps is not None and server_name not in self.allowed_mcps:
                    raise PermissionError(f"MCP server {server_name!r} is not allowed for this session")
                call_kwargs: dict[str, Any] = {"arguments": params.get("arguments")}
                if params.get("timeout") is not None:
                    call_kwargs["timeout"] = float(params["timeout"])
                result = await mgr.call_tool(
                    server_name,
                    str(params.get("tool", "")),
                    **call_kwargs,
                )
            else:
                raise ValueError(f"Unknown host RPC method: {method!r}")

            write_frame(
                {
                    "type": "host_response",
                    "id": req_id,
                    "ok": True,
                    "result": result,
                    "servers": self._list_allowed_mcp_servers_for(mgr),
                    "images": images,
                }
            )
        except Exception as exc:
            write_frame(
                {
                    "type": "host_response",
                    "id": req_id,
                    "ok": False,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "servers": self._list_allowed_mcp_servers_for(mgr),
                }
            )
        finally:
            _IMAGE_CALLBACK.reset(cb_token)
            _HOST_IMAGE_SINK.reset(token)

    def _filter_mcp_servers(self, servers: Any) -> Any:
        if self.allowed_mcps is None or not isinstance(servers, list):
            return servers
        return [s for s in servers if str(s) in self.allowed_mcps]

    def _filter_mcp_results(self, result: Any) -> Any:
        if self.allowed_mcps is None or not isinstance(result, list):
            return result
        return [
            item for item in result if isinstance(item, Mapping) and str(item.get("server", "")) in self.allowed_mcps
        ]

    def _schedule_close(
        self,
        coro_factory: Callable[[], Coroutine[Any, Any, Any]],
        *,
        target_loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        try:
            current_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        loop: asyncio.AbstractEventLoop | None = None
        for candidate in (target_loop, self._owner_loop, current_loop):
            if candidate is not None and candidate.is_running() and not candidate.is_closed():
                loop = candidate
                break

        if loop is None:
            with contextlib.suppress(Exception):
                asyncio.run(coro_factory())
            return

        def _spawn() -> None:
            task = loop.create_task(coro_factory())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

        if loop is current_loop:
            _spawn()
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_spawn)

    async def aclose(self) -> None:
        self.cancel_all()
        self._invalidate_server_cache()
        mgr, self._host_mcp = self._host_mcp, None
        if mgr is not None and not self.shared_host_mcp:
            with contextlib.suppress(Exception):
                await mgr.close()

    def reload_mcp(self) -> None:
        """Drop the cached host MCP manager so the next call reloads config.

        Unlike ``close_mcp()``, in-flight RPCs are left undisturbed: if any are
        running when the config changes, closing the previous manager waits
        until they finish so an active turn's MCP call is never torn down.
        """
        self._invalidate_server_cache()
        mgr, self._host_mcp = self._host_mcp, None
        if mgr is None or self.shared_host_mcp:
            return
        with self._cancel_lock:
            inflight_tasks = [(loop, task) for loop, task in self._inflight.values() if not task.done()]
        preferred_loop = inflight_tasks[0][0] if inflight_tasks else self._owner_loop

        async def _close_after_inflight() -> None:
            current_loop = asyncio.get_running_loop()
            same_loop_tasks = [t for lp, t in inflight_tasks if lp is current_loop]
            if same_loop_tasks:
                await asyncio.gather(*same_loop_tasks, return_exceptions=True)
            with contextlib.suppress(Exception):
                close_coro = mgr.close()
                if asyncio.iscoroutine(close_coro):
                    await close_coro

        self._schedule_close(_close_after_inflight, target_loop=preferred_loop)

    def close_mcp(self) -> None:
        self.cancel_all()
        self._invalidate_server_cache()
        mgr, self._host_mcp = self._host_mcp, None
        if mgr is not None and not self.shared_host_mcp:

            async def _close_mgr() -> None:
                with contextlib.suppress(Exception):
                    close_coro = mgr.close()
                    if asyncio.iscoroutine(close_coro):
                        await close_coro

            self._schedule_close(_close_mgr, target_loop=self._owner_loop)
