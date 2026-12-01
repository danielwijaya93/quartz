"""In-kernel MCP client manager (stdio and streamable HTTP) without polluting LLM tool schemas."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import re
import tempfile
import warnings
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from quartz.settings import is_project_trusted

logger = logging.getLogger(__name__)


def default_mcp_config_path() -> Path:
    """Return the active MCP config file path (MCP_CONFIG or ~/.quartz/mcp.json)."""
    env_cfg = os.getenv("MCP_CONFIG")
    if env_cfg:
        return Path(env_cfg).expanduser().resolve()
    return (Path.home() / ".quartz" / "mcp.json").resolve()


def default_mcp_cache_path() -> Path:
    """Return the local MCP tool-schema cache path (~/.quartz/mcp_cache.json)."""
    return Path.home() / ".quartz" / "mcp_cache.json"


def load_mcp_tool_cache(cache_path: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    """Load cached MCP tool names and parameter lists by server name."""
    path = cache_path or default_mcp_cache_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_mcp_tool_cache(
    updates: dict[str, list[dict[str, Any]]],
    cache_path: Path | None = None,
) -> None:
    """Merge and persist MCP tool summaries into the local cache file."""
    path = cache_path or default_mcp_cache_path()
    existing = load_mcp_tool_cache(path)
    existing.update(updates)
    try:
        _write_mcp_json(path, existing)
    except Exception:
        logger.debug("Failed to save MCP tool cache", exc_info=True)


def invalidate_mcp_tool_cache(server: str, cache_path: Path | None = None) -> None:
    """Remove cached tool entries for `server` so the next lookup refreshes from the server."""
    path = cache_path or default_mcp_cache_path()
    existing = load_mcp_tool_cache(path)
    if server not in existing:
        return
    del existing[server]
    try:
        _write_mcp_json(path, existing)
    except Exception:
        logger.debug("Failed to invalidate MCP tool cache", exc_info=True)


_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand_env_vars(value: str, env: Mapping[str, str] | None = None) -> str:
    """Expand `${VAR}` placeholders from `env` (defaulting to `os.environ`)."""
    source = os.environ if env is None else env
    return _ENV_VAR_RE.sub(lambda m: source.get(m.group(1), m.group(0)), value)


def load_raw_mcp_config(config_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read all server entries from the MCP config file without filtering disabled ones."""
    path = config_path or default_mcp_config_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    mcp_servers = data.get("mcpServers")
    if not isinstance(mcp_servers, dict):
        return {}
    return {str(k): v for k, v in mcp_servers.items() if isinstance(v, dict)}


def _write_mcp_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write MCP config JSON with 0o600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            os.chmod(tmp_path, 0o600)
            tmp.write(json.dumps(data, indent=2) + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def add_mcp_server(
    name: str, spec: dict[str, Any], config_path: Path | None = None
) -> Path:
    """Add or update an MCP server entry in ~/.quartz/mcp.json (or MCP_CONFIG)."""
    path = config_path or default_mcp_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}
    mcp_servers = data.setdefault("mcpServers", {})
    if not isinstance(mcp_servers, dict):
        mcp_servers = {}
        data["mcpServers"] = mcp_servers
    mcp_servers[name] = spec
    _write_mcp_json(path, data)
    return path


def remove_mcp_server(name: str, config_path: Path | None = None) -> bool:
    """Remove an MCP server entry from ~/.quartz/mcp.json (or MCP_CONFIG)."""
    path = config_path or default_mcp_config_path()
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    mcp_servers = data.get("mcpServers")
    if not isinstance(mcp_servers, dict) or name not in mcp_servers:
        return False
    del mcp_servers[name]
    _write_mcp_json(path, data)
    return True


def set_mcp_server_enabled(
    name: str, enabled: bool, config_path: Path | None = None
) -> bool:
    """Enable or disable an existing MCP server entry in ~/.quartz/mcp.json."""
    path = config_path or default_mcp_config_path()
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    mcp_servers = data.get("mcpServers")
    if not isinstance(mcp_servers, dict) or name not in mcp_servers or not isinstance(mcp_servers[name], dict):
        return False
    if enabled:
        mcp_servers[name].pop("enabled", None)
    else:
        mcp_servers[name]["enabled"] = False
    _write_mcp_json(path, data)
    return True


def project_mcp_config_path(cwd: Path) -> Path:
    """Return the project-local MCP config path (`<cwd>/.quartz/mcp.json`)."""
    return (cwd / ".quartz" / "mcp.json").resolve()


def load_mcp_servers(
    cwd: Path | None = None,
    *,
    trusted: bool | None = None,
) -> dict[str, dict[str, Any]]:
    """Discover enabled MCP servers: global config (or MCP_CONFIG) plus trusted `<cwd>/.quartz/mcp.json`.

    Trusted project `.quartz/mcp.json` entries override global entries of the same name
    (matching `.quartz/helpers.py`). Untrusted projects' `.quartz/mcp.json` files are
    skipped with a warning.
    """
    global_raw = load_raw_mcp_config()
    merged = dict(global_raw)
    if cwd is not None:
        project_path = project_mcp_config_path(cwd)
        if project_path != default_mcp_config_path() and project_path.is_file():
            is_trusted = is_project_trusted(cwd) if trusted is None else trusted
            if is_trusted:
                merged.update(load_raw_mcp_config(project_path))
            else:
                warnings.warn(
                    f"Skipped untrusted project MCP config at {project_path}. "
                    "Pass --trust-project or set QUARTZ_TRUST_PROJECT=1 to enable.",
                    UserWarning,
                    stacklevel=2,
                )
    return {name: spec for name, spec in merged.items() if spec.get("enabled", True) is not False}


DEFAULT_CALL_TIMEOUT = 60.0
DEFAULT_CONNECT_TIMEOUT = 30.0
_TRANSPORT_ERROR_CODES = {-32001, -32000}  # REQUEST_TIMEOUT, CONNECTION_CLOSED


def _is_application_error(exc: BaseException) -> bool:
    """True for MCP JSON-RPC errors returned by a healthy server (the session stays usable)."""
    try:
        from mcp.shared.exceptions import MCPError
    except ImportError:  # pragma: no cover - older SDKs
        return False
    return isinstance(exc, MCPError) and getattr(exc, "code", None) not in _TRANSPORT_ERROR_CODES


def _unwrap_tool_result(
    result: Any,
    image_sink: list[dict[str, str]] | None = None,
) -> Any:
    """Convert an MCP CallToolResult into plain Python values."""
    if getattr(result, "isError", False):
        texts = [getattr(c, "text", str(c)) for c in (getattr(result, "content", None) or [])]
        raise RuntimeError("\n".join(texts) or "MCP tool returned an error")

    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        return structured

    content = getattr(result, "content", None) or []
    if not content:
        return None

    parsed_items: list[Any] = []
    for item in content:
        if getattr(item, "type", None) == "image" and getattr(item, "data", None):
            mime = str(getattr(item, "mimeType", None) or getattr(item, "mime_type", None) or "image/png")
            data = str(item.data)
            if image_sink is not None:
                image_sink.append({"mime_type": mime, "data": data})
            parsed_items.append({"type": "image", "mimeType": mime})
            continue
        text = getattr(item, "text", None)
        if text is not None:
            stripped = text.strip()
            if (stripped.startswith("{") and stripped.endswith("}")) or (
                stripped.startswith("[") and stripped.endswith("]")
            ):
                try:
                    parsed_items.append(json.loads(stripped))
                    continue
                except json.JSONDecodeError:
                    pass
            parsed_items.append(text)
        else:
            parsed_items.append(str(item))

    return parsed_items[0] if len(parsed_items) == 1 else parsed_items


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


_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})


def _build_retry_transport(max_retries: int = 2, base_delay: float = 0.5) -> Any:
    """Return an httpx2 AsyncBaseTransport that retries transient HTTP errors."""
    import httpx2

    class _RetryTransport(httpx2.AsyncBaseTransport):
        def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
            self._inner = inner

        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            for attempt in range(max_retries + 1):
                try:
                    response = await self._inner.handle_async_request(request)
                except (httpx2.ConnectError, httpx2.ReadTimeout):
                    if attempt >= max_retries:
                        raise
                    await asyncio.sleep(base_delay * (2**attempt))
                    continue

                if response.status_code not in _RETRYABLE_STATUS_CODES or attempt >= max_retries:
                    return response
                await response.aclose()
                await asyncio.sleep(base_delay * (2**attempt))
            return await self._inner.handle_async_request(request)

        async def aclose(self) -> None:
            await self._inner.aclose()

    return _RetryTransport(httpx2.AsyncHTTPTransport())


_STDERR_TAIL_MAX_BYTES = 4096
_STDERR_TAIL_MAX_LINES = 20


def _read_stderr_tail(fh: Any, *, max_bytes: int = _STDERR_TAIL_MAX_BYTES, max_lines: int = _STDERR_TAIL_MAX_LINES) -> str:
    """Read the last non-empty lines from a stdio MCP stderr capture file."""
    if fh is None or getattr(fh, "closed", True):
        return ""
    try:
        fh.flush()
        fh.seek(0, os.SEEK_END)
        size = int(fh.tell())
        if size <= 0:
            return ""
        fh.seek(max(0, size - max_bytes))
        text = str(fh.read())
    except (OSError, ValueError):
        return ""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines[-max_lines:])


class _ServerHandle:
    """Owns one MCP server AsyncExitStack on a single task so AnyIO scopes exit cleanly."""

    def __init__(self, server: str, spec: dict[str, Any], cwd: Path, connect_timeout: float) -> None:
        self.server = server
        self._spec = spec
        self._cwd = cwd
        self._connect_timeout = connect_timeout
        self._errlog: Any = None
        self._close_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._ready: asyncio.Future[Any] = loop.create_future()
        self._owner_task: asyncio.Task[None] = asyncio.create_task(
            self._run(), name=f"mcp-server-{server}"
        )

    def stderr_tail(self) -> str:
        return _read_stderr_tail(self._errlog)

    async def wait_ready(self) -> Any:
        return await self._ready

    async def aclose(self) -> None:
        self._close_event.set()
        if not self._owner_task.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._owner_task

    async def _open_session(self, stack: AsyncExitStack) -> Any:
        from mcp import ClientSession

        spec = self._spec
        server = self.server
        if "command" in spec:
            from mcp.client.stdio import StdioServerParameters, stdio_client

            merged_env = os.environ.copy()
            if isinstance(spec.get("env"), dict):
                merged_env.update(
                    {str(k): expand_env_vars(str(v), merged_env) for k, v in spec["env"].items()}
                )

            params = StdioServerParameters(
                command=str(spec["command"]),
                args=[str(a) for a in spec.get("args", [])],
                env=merged_env,
                cwd=str(spec["cwd"]) if spec.get("cwd") else str(self._cwd),
            )
            errlog = stack.enter_context(
                tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace")  # noqa: SIM115
            )
            self._errlog = errlog
            read_stream, write_stream = await stack.enter_async_context(
                stdio_client(params, errlog=errlog)
            )
        elif "url" in spec:
            import httpx2
            from mcp.client.streamable_http import streamable_http_client

            from quartz.mcp.oauth import build_oauth_provider, server_uses_static_auth

            headers: dict[str, str] = {}
            if isinstance(spec.get("headers"), dict):
                headers.update(
                    {str(k): expand_env_vars(str(v)) for k, v in spec["headers"].items()}
                )
            if spec.get("x-api-key"):
                headers.setdefault("x-api-key", expand_env_vars(str(spec["x-api-key"])))

            url = str(spec["url"])
            auth = None
            if not server_uses_static_auth(spec) and spec.get("oauth", True) is not False:
                auth = build_oauth_provider(server, url)

            http_client = await stack.enter_async_context(
                httpx2.AsyncClient(
                    headers=headers or None,
                    auth=auth,
                    transport=_build_retry_transport(),
                    timeout=httpx2.Timeout(30.0, read=300.0),
                )
            )

            streams = await stack.enter_async_context(
                streamable_http_client(url, http_client=http_client)
            )
            read_stream, write_stream = streams[0], streams[1]
        else:
            raise ValueError(f"MCP server {server!r} must define either 'command' or 'url'")

        async def _on_message(message: Any) -> None:
            root_msg = getattr(message, "root", message)
            if getattr(root_msg, "method", None) == "notifications/tools/list_changed":
                invalidate_mcp_tool_cache(server)

        session_kwargs: dict[str, Any] = {}
        if "message_handler" in inspect.signature(ClientSession).parameters:
            session_kwargs["message_handler"] = _on_message
        session = await stack.enter_async_context(
            ClientSession(read_stream, write_stream, **session_kwargs)
        )
        await session.initialize()
        return session

    async def _run(self) -> None:
        stack = AsyncExitStack()
        try:
            async with asyncio.timeout(self._connect_timeout):
                session = await self._open_session(stack)
            if not self._ready.done():
                self._ready.set_result(session)
            await self._close_event.wait()
        except TimeoutError:
            tail = self.stderr_tail()
            detail = f" (stderr: {tail})" if tail else ""
            err = TimeoutError(
                f"MCP server {self.server!r} connection/initialize timed out after {self._connect_timeout:g}s{detail}"
            )
            if not self._ready.done():
                self._ready.set_exception(err)
        except BaseException as exc:
            tail = self.stderr_tail()
            if tail:
                logger.warning("MCP server %r failed (stderr: %s)", self.server, tail)
            if not self._ready.done():
                self._ready.set_exception(exc)
        finally:
            with contextlib.suppress(TimeoutError, Exception):
                async with asyncio.timeout(3.0):
                    await stack.aclose()
            self._errlog = None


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
        self._locks: dict[str, asyncio.Lock] = {}
        self._on_image = on_image

    def __getattr__(self, server: str) -> _MCPServerProxy:
        if server.startswith("__") and server.endswith("__"):
            raise AttributeError(server)
        return _MCPServerProxy(self, server)

    def __getitem__(self, server: str) -> _MCPServerProxy:
        return _MCPServerProxy(self, server)

    def _servers(self) -> dict[str, dict[str, Any]]:
        return load_mcp_servers(self._cwd)

    def list_servers(self) -> list[str]:
        """Return configured MCP server names."""
        return sorted(self._servers().keys())

    async def _get_session(self, server: str) -> Any:
        if server in self._sessions:
            return self._sessions[server]

        lock = self._locks.setdefault(server, asyncio.Lock())
        async with lock:
            if server in self._sessions:
                return self._sessions[server]
            return await self._connect_session(server)

    @staticmethod
    def _connect_timeout(spec: Mapping[str, Any]) -> float:
        raw = spec.get("connect_timeout", DEFAULT_CONNECT_TIMEOUT)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return DEFAULT_CONNECT_TIMEOUT
        return value if value > 0 else DEFAULT_CONNECT_TIMEOUT

    async def _connect_session(self, server: str) -> Any:
        servers = self._servers()
        if server not in servers:
            available = ", ".join(sorted(servers)) or "(none)"
            raise KeyError(f"Unknown MCP server {server!r}. Configured: {available}")

        spec = servers[server]
        connect_timeout = self._connect_timeout(spec)
        handle = _ServerHandle(server, spec, self._cwd, connect_timeout)
        try:
            session = await handle.wait_ready()
        except BaseException:
            await handle.aclose()
            raise
        self._stacks[server] = handle
        self._sessions[server] = session
        return session

    async def _list_tools_for(self, target_servers: list[str]) -> list[dict[str, Any]]:
        """Fetch tools for `target_servers` and persist them to the local cache."""
        if not target_servers:
            return []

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
                    "inputSchema": getattr(tool, "input_schema", getattr(tool, "inputSchema", {})),
                }
                for tool in resp.tools
            ]

        batches = await asyncio.gather(*(_fetch_one(srv) for srv in target_servers))
        cache_updates: dict[str, list[dict[str, Any]]] = {}
        for srv, batch in zip(target_servers, batches, strict=False):
            cache_updates[srv] = [
                {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "args": list((t.get("inputSchema") or {}).get("properties", {}).keys()),
                }
                for t in batch
            ]
        if cache_updates:
            save_mcp_tool_cache(cache_updates)
        return [item for batch in batches for item in batch]

    async def list_tools(
        self, server: str | None = None, *, refresh: bool = False
    ) -> list[dict[str, Any]]:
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
        scored.sort(key=lambda row: (row[0], row[1], row[2]))
        matched = [row[3] for row in scored]
        return matched[:limit] if limit is not None else matched

    async def _drop_session(self, server: str, session: Any | None = None) -> None:
        """Tear down a server session under its lock (skipped if already replaced by `session`'s successor)."""
        lock = self._locks.setdefault(server, asyncio.Lock())
        async with lock:
            if session is not None and self._sessions.get(server) is not session:
                return
            self._sessions.pop(server, None)
            stack = self._stacks.pop(server, None)
        if stack is not None:
            try:
                await stack.aclose()
            except Exception:
                logger.debug("Failed to close MCP server stack", exc_info=True)

    def _call_timeout(self, server: str) -> float:
        raw = self._servers().get(server, {}).get("timeout", DEFAULT_CALL_TIMEOUT)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return DEFAULT_CALL_TIMEOUT
        return value if value > 0 else DEFAULT_CALL_TIMEOUT

    def _server_stderr_tail(self, server: str) -> str:
        handle = self._stacks.get(server)
        tail_fn = getattr(handle, "stderr_tail", None)
        return str(tail_fn()) if callable(tail_fn) else ""

    async def call_tool(
        self, server: str, tool: str, arguments: dict[str, Any] | None = None
    ) -> Any:
        """Call a tool on an MCP server and return the unwrapped Python result."""
        session = await self._get_session(server)
        timeout = self._call_timeout(server)
        try:
            result = await asyncio.wait_for(session.call_tool(tool, arguments or {}), timeout=timeout)
        except TimeoutError:
            tail = self._server_stderr_tail(server)
            await self._drop_session(server, session)
            detail = f" (stderr: {tail})" if tail else ""
            raise TimeoutError(f"MCP tool {server}.{tool} timed out after {timeout:g}s{detail}") from None
        except Exception as exc:
            if not _is_application_error(exc):
                tail = self._server_stderr_tail(server)
                if tail:
                    logger.warning("MCP tool %s.%s transport error (stderr: %s)", server, tool, tail)
                await self._drop_session(server, session)
            raise
        images: list[dict[str, str]] = []
        unwrapped = _unwrap_tool_result(result, image_sink=images)
        if self._on_image is not None:
            for img in images:
                self._on_image(img)
        return unwrapped

    async def close(self, timeout: float = 3.0) -> None:
        """Close all active MCP client sessions concurrently with a bounded timeout."""
        stacks = list(self._stacks.values())
        self._stacks.clear()
        self._sessions.clear()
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
        return _MCPServerProxy(self, server)  # type: ignore[arg-type]

    def __getitem__(self, server: str) -> _MCPServerProxy:
        return _MCPServerProxy(self, server)  # type: ignore[arg-type]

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

    async def _call(
        self, method: str, params: dict[str, Any] | None = None, timeout: float | None = 65.0
    ) -> Any:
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

    async def list_tools(
        self, server: str | None = None, *, refresh: bool = False
    ) -> list[dict[str, Any]]:
        """List tools from one MCP server or all configured servers via the host."""
        res = await self._call("mcp.list_tools", {"server": server, "refresh": refresh})
        return list(res) if isinstance(res, list) else []

    async def search_tools(
        self, query: str = "", limit: int = 20, *, refresh: bool = False
    ) -> list[dict[str, Any]]:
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
        timeout: float = 60.0,
    ) -> Any:
        """Call a tool on an MCP server via the host and return the unwrapped Python result."""
        rpc_timeout = (timeout + 5.0) if timeout is not None else None
        return await self._call(
            "mcp.call_tool",
            {
                "server": server,
                "tool": tool,
                "arguments": dict(arguments) if arguments is not None else {},
                "timeout": timeout,
            },
            timeout=rpc_timeout,
        )

    async def close(self) -> None:
        """No-op in the proxy; the host owns and closes MCP sessions."""
        return None
