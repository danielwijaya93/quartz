"""MCP server process/HTTP session handle, transport retry, and result unwrapping."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from quartz.mcp.config import expand_env_vars, invalidate_mcp_tool_cache

logger = logging.getLogger(__name__)

_TRANSPORT_ERROR_CODES = frozenset({-32001, -32000})  # REQUEST_TIMEOUT, CONNECTION_CLOSED
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_STDERR_TAIL_MAX_BYTES = 4096
_STDERR_TAIL_MAX_LINES = 20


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


def _build_retry_transport(max_retries: int = 2, base_delay: float = 0.5) -> Any:
    """Return an httpx2 AsyncBaseTransport that retries transient HTTP errors."""
    import httpx2

    class _RetryTransport(httpx2.AsyncBaseTransport):
        def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
            self._inner = inner

        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            body = getattr(request, "content", b"") or b""
            is_tool_call = request.method.upper() == "POST" and b'"tools/call"' in body
            for attempt in range(max_retries + 1):
                try:
                    response = await self._inner.handle_async_request(request)
                except httpx2.ConnectError:
                    if attempt >= max_retries:
                        raise
                    await asyncio.sleep(base_delay * (2**attempt))
                    continue
                except httpx2.ReadTimeout:
                    if is_tool_call or attempt >= max_retries:
                        raise
                    await asyncio.sleep(base_delay * (2**attempt))
                    continue

                if (
                    is_tool_call
                    or response.status_code not in _RETRYABLE_STATUS_CODES
                    or attempt >= max_retries
                ):
                    return response
                await response.aclose()
                await asyncio.sleep(base_delay * (2**attempt))
            raise AssertionError("unreachable")

        async def aclose(self) -> None:
            await self._inner.aclose()

    return _RetryTransport(httpx2.AsyncHTTPTransport())


def _read_stderr_tail(
    fh: Any,
    *,
    max_bytes: int = _STDERR_TAIL_MAX_BYTES,
    max_lines: int = _STDERR_TAIL_MAX_LINES,
) -> str:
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
            if not self._ready.done():
                self._owner_task.cancel()
            try:
                await self._owner_task
            except asyncio.CancelledError:
                if not self._owner_task.done():
                    self._owner_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await self._owner_task
                raise
            except Exception:
                logger.debug("MCP server %r closed with error", self.server, exc_info=True)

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
                headers.update({str(k): expand_env_vars(str(v)) for k, v in spec["headers"].items()})
            if spec.get("x-api-key") and "x-api-key" not in headers:
                headers["x-api-key"] = expand_env_vars(str(spec["x-api-key"]))

            url = str(spec["url"])
            auth = (
                build_oauth_provider(server, url)
                if not server_uses_static_auth(spec) and spec.get("oauth", True) is not False
                else None
            )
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
