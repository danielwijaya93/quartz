"""Async MCP client: server processes, JSON-RPC sessions, tool proxies.

Config-file and tool-cache I/O lives in `quartz.mcp.config`; this module owns
the running side -- spawning servers, retrying transports, unwrapping results,
and pooling sessions.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import operator
import os
import threading
from collections import defaultdict
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, cast

from quartz.mcp.config import (
    _stat_sig,
    default_mcp_config_path,
    load_mcp_servers,
    load_mcp_tool_cache,
    project_mcp_config_path,
    save_mcp_tool_cache,
)
from quartz.mcp.handle import (
    _build_retry_transport as _build_retry_transport,
)
from quartz.mcp.handle import (
    _is_application_error as _is_application_error,
)
from quartz.mcp.handle import (
    _read_stderr_tail as _read_stderr_tail,
)
from quartz.mcp.handle import (
    _ServerHandle as _ServerHandle,
)
from quartz.mcp.handle import (
    _unwrap_tool_result as _unwrap_tool_result,
)

logger = logging.getLogger(__name__)

DEFAULT_CALL_TIMEOUT = 60.0
DEFAULT_CONNECT_TIMEOUT = 30.0

_IMAGE_CALLBACK: contextvars.ContextVar[Callable[[dict[str, str]], None] | None] = contextvars.ContextVar(
    "quartz_mcp_image_callback", default=None
)
_DRAIN_TASKS: set[asyncio.Task[None]] = set()


class _MCPToolProxy:
    """Callable proxy for `await mcp.<server>.<tool>(**kwargs)`."""

    def __init__(self, manager: MCPManager, server: str, tool: str) -> None:
        self._manager = manager
        self._server = server
        self._tool = tool

    def __call__(self, args: dict[str, Any] | None = None, /, **kwargs: Any) -> Any:
        if args is not None:
            if not isinstance(args, dict):
                raise TypeError(f"Expected dict arguments or keyword args, got {type(args).__name__}")
            merged = {**args, **kwargs}
        else:
            merged = kwargs
        return self._manager.call_tool(self._server, self._tool, arguments=merged)

    def __repr__(self) -> str:
        return f"<MCPTool {self._server}.{self._tool}>"


class _MCPServerProxy:
    """Attribute/item proxy for `mcp.<server>` and `mcp['server']`."""

    def __init__(self, manager: MCPManager, server: str) -> None:
        self._manager = manager
        self._server = server

    def __getattr__(self, tool: str) -> _MCPToolProxy:
        if tool.startswith("__") and tool.endswith("__"):
            raise AttributeError(tool)
        return _MCPToolProxy(self._manager, self._server, tool)

    def __getitem__(self, tool: str) -> _MCPToolProxy:
        return _MCPToolProxy(self._manager, self._server, tool)

    def __repr__(self) -> str:
        return f"<MCPServer {self._server!r}>"


class MCPManager:
    """Lazy-connecting MCP client exposed as `mcp` inside the Python REPL."""

    def __init__(
        self,
        cwd: Path | None = None,
        *,
        on_image: Callable[[dict[str, str]], None] | None = None,
    ) -> None:
        self._cwd = (cwd or Path.cwd()).resolve()
        self._stacks: dict[str, Any] = {}
        self._sessions: dict[str, Any] = {}
        self._timeouts: dict[str, float] = {}
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._on_image = on_image
        self._state_lock = threading.Lock()
        self._owner_loop: asyncio.AbstractEventLoop | None = None
        self._active_calls = 0
        self._retiring = False
        self._close_scheduled = False
        self._closed = False
        self._servers_cache: (
            tuple[str, tuple[int, int, int] | None, tuple[int, int, int] | None, dict[str, dict[str, Any]], list[str]]
            | None
        ) = None
        self._proj_cfg_path: Path = project_mcp_config_path(self._cwd)

    @property
    def owner_loop(self) -> asyncio.AbstractEventLoop | None:
        """Event loop that owns this manager's active server handles."""
        with self._state_lock:
            return self._owner_loop

    @property
    def active_calls(self) -> int:
        """Number of currently executing MCP operations on this manager."""
        with self._state_lock:
            return self._active_calls

    @property
    def is_closed(self) -> bool:
        """Whether ``close()`` has started or completed."""
        with self._state_lock:
            return self._closed

    def set_on_image(self, on_image: Callable[[dict[str, str]], None] | None) -> None:
        """Update the default image callback when a non-None callback is supplied."""
        if on_image is not None:
            self._on_image = on_image

    def request_retire(self) -> bool:
        """Mark manager retiring for graceful reload drain.

        Returns ``True`` if idle (caller should schedule ``close()`` now), or
        ``False`` if in-flight calls remain (``close()`` will run automatically
        when the last in-flight call finishes).
        """
        with self._state_lock:
            self._retiring = True
            if self._active_calls == 0:
                self._close_scheduled = True
                self._closed = True
                return True
            return False

    @contextlib.asynccontextmanager
    async def _track_inflight(self) -> AsyncGenerator[None]:
        loop = asyncio.get_running_loop()
        with self._state_lock:
            if self._owner_loop is None or self._owner_loop.is_closed():
                self._owner_loop = loop
            self._active_calls += 1
        try:
            yield
        finally:
            should_close = False
            with self._state_lock:
                self._active_calls -= 1
                if self._retiring and self._active_calls == 0 and not self._close_scheduled:
                    self._close_scheduled = True
                    should_close = True
            if should_close:
                task = asyncio.create_task(self.close())
                _DRAIN_TASKS.add(task)
                task.add_done_callback(_DRAIN_TASKS.discard)
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(task)

    def __getattr__(self, server: str) -> _MCPServerProxy:
        if server.startswith("__") and server.endswith("__"):
            raise AttributeError(server)
        return _MCPServerProxy(self, server)

    def __getitem__(self, server: str) -> _MCPServerProxy:
        return _MCPServerProxy(self, server)

    def _servers_and_names(self) -> tuple[dict[str, dict[str, Any]], list[str]]:
        env_cfg = os.getenv("MCP_CONFIG") or ""
        cached = self._servers_cache
        if cached is not None and cached[0] == env_cfg:
            global_path = Path(env_cfg).expanduser() if env_cfg else Path.home() / ".quartz" / "mcp.json"
            g_sig = _stat_sig(global_path)
            p_sig = _stat_sig(self._proj_cfg_path)
            if cached[1] == g_sig and cached[2] == p_sig:
                return cached[3], cached[4]
        global_path = default_mcp_config_path()
        g_sig = _stat_sig(global_path)
        p_sig = _stat_sig(self._proj_cfg_path)
        servers = load_mcp_servers(self._cwd)
        names = sorted(servers.keys())
        self._servers_cache = (env_cfg, g_sig, p_sig, servers, names)
        return servers, names

    def _servers(self) -> dict[str, dict[str, Any]]:
        return self._servers_and_names()[0]

    def list_servers(self) -> list[str]:
        """Return configured MCP server names."""
        servers = self._servers()
        cached = self._servers_cache
        if cached is not None and servers is cached[3]:
            return list(cached[4])
        return sorted(servers.keys())

    async def _get_session(self, server: str) -> Any:
        if server in self._sessions:
            return self._sessions[server]

        lock = self._locks[server]
        async with lock:
            if server in self._sessions:
                return self._sessions[server]
            return await self._connect_session(server)

    @staticmethod
    def _connect_timeout(spec: Mapping[str, Any]) -> float:
        raw = spec.get("connect_timeout", DEFAULT_CONNECT_TIMEOUT)
        try:
            value = float(raw)
        except TypeError, ValueError:
            return DEFAULT_CONNECT_TIMEOUT
        return value if value > 0 else DEFAULT_CONNECT_TIMEOUT

    async def _connect_session(self, server: str) -> Any:
        loop = asyncio.get_running_loop()
        with self._state_lock:
            if self._closed:
                raise RuntimeError(f"MCPManager is closed; cannot connect to {server!r}")
            if self._owner_loop is None or self._owner_loop.is_closed():
                self._owner_loop = loop
        servers = self._servers()
        if server not in servers:
            available = ", ".join(sorted(servers)) or "(none)"
            raise KeyError(f"Unknown MCP server {server!r}. Configured: {available}")

        spec = servers[server]
        connect_timeout = self._connect_timeout(spec)
        raw_timeout = spec.get("timeout", DEFAULT_CALL_TIMEOUT)
        try:
            call_timeout = float(raw_timeout)
        except TypeError, ValueError:
            call_timeout = DEFAULT_CALL_TIMEOUT
        if call_timeout <= 0:
            call_timeout = DEFAULT_CALL_TIMEOUT

        handle = _ServerHandle(server, spec, self._cwd, connect_timeout)
        try:
            session = await handle.wait_ready()
        except BaseException:
            await handle.aclose()
            raise
        if self._closed:
            await handle.aclose()
            raise RuntimeError(f"MCPManager was closed while connecting to {server!r}")
        self._stacks[server] = handle
        self._sessions[server] = session
        self._timeouts[server] = call_timeout
        return session

    async def _list_tools_for(self, target_servers: list[str]) -> list[dict[str, Any]]:
        """Fetch tools for `target_servers` and persist them to the local cache."""
        if not target_servers:
            return []

        async with self._track_inflight():
            return await self._list_tools_for_tracked(target_servers)

    async def _list_tools_for_tracked(self, target_servers: list[str]) -> list[dict[str, Any]]:

        async def _fetch_one(srv: str) -> list[dict[str, Any]]:
            session = await self._get_session(srv)
            try:
                resp = await session.list_tools()
            except Exception as exc:
                if not _is_application_error(exc):
                    await self._drop_session(srv, session)
                raise
            return [
                {
                    "server": srv,
                    "name": tool.name,
                    "description": tool.description or "",
                    "inputSchema": (schema := getattr(tool, "input_schema", getattr(tool, "inputSchema", {}))),
                    "args": list((schema or {}).get("properties", {}).keys()),
                }
                for tool in resp.tools
            ]

        if len(target_servers) == 1:
            batches: list[list[dict[str, Any]] | BaseException] = [await _fetch_one(target_servers[0])]
        else:
            batches = list(await asyncio.gather(*(_fetch_one(srv) for srv in target_servers), return_exceptions=True))
        cache_updates: dict[str, list[dict[str, Any]]] = {}
        collected: list[dict[str, Any]] = []
        for srv, batch in zip(target_servers, batches, strict=False):
            if isinstance(batch, BaseException):
                if isinstance(batch, asyncio.CancelledError):
                    raise batch
                logger.warning("Failed to list MCP tools for server %r: %s", srv, batch)
                continue
            cache_updates[srv] = [
                {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "args": list((t.get("inputSchema") or {}).get("properties", {}).keys()),
                }
                for t in batch
            ]
            collected.extend(batch)
        if cache_updates:
            await asyncio.to_thread(save_mcp_tool_cache, cache_updates)
        return collected

    async def list_tools(self, server: str | None = None, *, refresh: bool = False) -> list[dict[str, Any]]:
        """List tools from one MCP server or all configured servers."""
        target_servers = [server] if server is not None else self.list_servers()
        if not refresh:
            cache = load_mcp_tool_cache()
            if all(srv in cache for srv in target_servers):
                return [
                    {
                        "server": srv,
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "args": t.get("args", []),
                    }
                    for srv in target_servers
                    for t in cache.get(srv, [])
                    if isinstance(t, dict) and t.get("name")
                ]
        return await self._list_tools_for(target_servers)

    async def search_tools(
        self, query: str = "", limit: int | None = None, *, refresh: bool = False
    ) -> list[dict[str, Any]]:
        """Search MCP tools by keyword across configured servers (cache-first unless refresh=True)."""
        terms = [t.lower() for t in query.split() if t.strip()]
        configured = self.list_servers()
        if refresh:
            all_tools = await self._list_tools_for(configured)
        else:
            cache = load_mcp_tool_cache()
            uncached = [srv for srv in configured if srv not in cache]
            if uncached:
                await self._list_tools_for(uncached)
                cache = load_mcp_tool_cache()
            all_tools = [
                {
                    "server": srv,
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "args": t.get("args", []),
                }
                for srv in configured
                for t in cache.get(srv, [])
                if isinstance(t, dict) and t.get("name")
            ]
        if not terms:
            return all_tools[:limit] if limit is not None else all_tools
        unique_terms = list(dict.fromkeys(terms))
        scored: list[tuple[int, int, int, dict[str, Any]]] = []
        for idx, tool in enumerate(all_tools):
            name_l = tool["name"].lower()
            server_l = tool["server"].lower()
            desc_l = tool["description"].lower()
            args_l = " ".join(str(a) for a in tool.get("args", [])).lower()
            hits = 0
            score = 0
            for t in unique_terms:
                term_score = (
                    (4 if t in name_l else 0)
                    + (3 if t in server_l else 0)
                    + (2 if t in desc_l else 0)
                    + (1 if t in args_l else 0)
                )
                if term_score > 0:
                    hits += 1
                    score += term_score
            if hits > 0:
                scored.append((-hits, -score, idx, tool))
        scored.sort(key=operator.itemgetter(0, 1, 2))
        matched = [row[3] for row in scored]
        return matched[:limit] if limit is not None else matched

    async def _drop_session(self, server: str, session: Any | None = None) -> None:
        """Tear down a server session under its lock (skipped if already replaced by `session`'s successor)."""
        lock = self._locks[server]
        async with lock:
            if session is not None and self._sessions.get(server) is not session:
                return
            self._sessions.pop(server, None)
            self._timeouts.pop(server, None)
            stack = self._stacks.pop(server, None)
        if stack is not None:
            try:
                await stack.aclose()
            except Exception:
                logger.debug("Failed to close MCP server stack", exc_info=True)

    def _call_timeout(self, server: str) -> float:
        cached = self._timeouts.get(server)
        if cached is not None:
            return cached
        raw = self._servers().get(server, {}).get("timeout", DEFAULT_CALL_TIMEOUT)
        try:
            value = float(raw)
        except TypeError, ValueError:
            return DEFAULT_CALL_TIMEOUT
        return value if value > 0 else DEFAULT_CALL_TIMEOUT

    def _server_stderr_tail(self, server: str) -> str:
        handle = self._stacks.get(server)
        tail_fn = getattr(handle, "stderr_tail", None)
        return str(tail_fn()) if callable(tail_fn) else ""

    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        on_image: Callable[[dict[str, str]], None] | None = None,
    ) -> Any:
        """Call a tool on an MCP server and return the unwrapped Python result."""
        async with self._track_inflight():
            session = await self._get_session(server)
            eff_timeout = timeout if (timeout is not None and timeout > 0) else self._call_timeout(server)
            try:
                result = await asyncio.wait_for(session.call_tool(tool, arguments or {}), timeout=eff_timeout)
            except TimeoutError:
                tail = self._server_stderr_tail(server)
                await self._drop_session(server, session)
                detail = f" (stderr: {tail})" if tail else ""
                raise TimeoutError(f"MCP tool {server}.{tool} timed out after {eff_timeout:g}s{detail}") from None
            except Exception as exc:
                if not _is_application_error(exc):
                    tail = self._server_stderr_tail(server)
                    if tail:
                        logger.warning("MCP tool %s.%s transport error (stderr: %s)", server, tool, tail)
                    await self._drop_session(server, session)
                raise
            images: list[dict[str, str]] = []
            unwrapped = _unwrap_tool_result(result, image_sink=images)
            cb = on_image if on_image is not None else (_IMAGE_CALLBACK.get() or self._on_image)
            if cb is not None:
                for img in images:
                    cb(img)
            return unwrapped

    async def close(self, timeout: float = 3.0) -> None:
        """Close all active MCP client sessions concurrently with a bounded timeout."""
        with self._state_lock:
            self._closed = True
            self._retiring = True
            self._close_scheduled = True
        stacks = list(self._stacks.values())
        self._stacks.clear()
        self._sessions.clear()
        self._timeouts.clear()
        if stacks:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError, Exception):
                await asyncio.wait_for(
                    asyncio.gather(*(stack.aclose() for stack in stacks), return_exceptions=True),
                    timeout=timeout,
                )


class HostMCPProxy:
    """In-kernel proxy that forwards MCP operations to the host-side MCPManager over JSONL."""

    def __init__(
        self,
        rpc: Callable[[str, dict[str, Any], float | None], Awaitable[dict[str, Any]]],
        *,
        initial_servers: list[str] | None = None,
        on_image: Callable[[dict[str, str]], None] | None = None,
    ) -> None:
        self._rpc = rpc
        self._servers_cache: list[str] = sorted(initial_servers or [])
        self._on_image = on_image

    def __getattr__(self, server: str) -> _MCPServerProxy:
        if server.startswith("__") and server.endswith("__"):
            raise AttributeError(server)
        return _MCPServerProxy(cast(MCPManager, self), server)

    def __getitem__(self, server: str) -> _MCPServerProxy:
        return _MCPServerProxy(cast(MCPManager, self), server)

    def set_servers(self, servers: list[str]) -> None:
        """Update the cached list of configured server names pushed from the host."""
        self._servers_cache = sorted(str(s) for s in servers)

    def list_servers(self) -> list[str]:
        """Return configured MCP server names."""
        return list(self._servers_cache)

    def _raise_remote_error(self, resp: dict[str, Any]) -> None:
        err_type = resp.get("error_type", "RuntimeError")
        msg = str(resp.get("error", "Host MCP request failed"))
        if err_type == "KeyError":
            raise KeyError(msg)
        if err_type == "TimeoutError":
            raise TimeoutError(msg)
        if err_type == "ValueError":
            raise ValueError(msg)
        raise RuntimeError(msg)

    async def _call(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = 65.0) -> Any:
        resp = await self._rpc(method, params or {}, timeout)
        if isinstance(resp.get("servers"), list):
            self.set_servers(resp["servers"])
        if not resp.get("ok"):
            self._raise_remote_error(resp)
        images = resp.get("images")
        if isinstance(images, list) and self._on_image is not None:
            for img in images:
                if isinstance(img, dict):
                    self._on_image(img)
        return resp.get("result")

    async def list_tools(self, server: str | None = None, *, refresh: bool = False) -> list[dict[str, Any]]:
        """List tools from one MCP server or all configured servers via the host."""
        res = await self._call("mcp.list_tools", {"server": server, "refresh": refresh})
        return list(res) if isinstance(res, list) else []

    async def search_tools(self, query: str = "", limit: int = 20, *, refresh: bool = False) -> list[dict[str, Any]]:
        """Search MCP tools by keyword across configured servers via the host."""
        res = await self._call(
            "mcp.search_tools",
            {"query": query, "limit": limit, "refresh": refresh},
        )
        return list(res) if isinstance(res, list) else []

    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Call a tool on an MCP server via the host and return the unwrapped Python result."""
        rpc_timeout = (timeout + 5.0) if timeout is not None else None
        payload: dict[str, Any] = {
            "server": server,
            "tool": tool,
            "arguments": dict(arguments) if arguments is not None else {},
        }
        if timeout is not None:
            payload["timeout"] = timeout
        return await self._call(
            "mcp.call_tool",
            payload,
            timeout=rpc_timeout,
        )

    async def close(self) -> None:
        """No-op in the proxy; the host owns and closes MCP sessions."""
        return None
