"""MCP server process/HTTP session handle, transport retry, and result unwrapping."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import re
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from quartz.mcp.config import expand_env_vars, invalidate_mcp_tool_cache, mark_mcp_tool_cache_dirty

logger = logging.getLogger(__name__)

_TRANSPORT_ERROR_CODES = frozenset({-32001, -32000})  # REQUEST_TIMEOUT, CONNECTION_CLOSED
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_METHOD_FIELD_RE = re.compile(rb'"method"\s*:\s*"([^"]{0,64})"')
_SMALL_BODY_LIMIT = 8_192
_STDERR_TAIL_MAX_BYTES = 4096
_STDERR_TAIL_MAX_LINES = 20
_STDERR_RING_MAX_BYTES = 16_384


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


def _is_non_retryable_post(request: Any, body: bytes) -> bool:
    """True for mutating ``tools/call`` POSTs without linearly scanning multi-MB payloads."""
    if request.method.upper() != "POST":
        return False
    retryable_ext = request.extensions.get("quartz_retryable")
    if isinstance(retryable_ext, bool):
        return not retryable_ext
    if not body:
        return False
    if len(body) <= _SMALL_BODY_LIMIT:
        try:
            parsed = json.loads(body)
        except ValueError, UnicodeDecodeError:
            return False
        return isinstance(parsed, dict) and parsed.get("method") == "tools/call"
    # Large body: check only head and tail for the JSON-RPC method field (O(1)).
    match = _METHOD_FIELD_RE.search(body[:1024]) or _METHOD_FIELD_RE.search(body[-1024:])
    if match is None:
        return True
    return match.group(1) == b"tools/call"


def _build_retry_transport(
    max_retries: int = 2,
    base_delay: float = 0.5,
    inner: Any | None = None,
) -> Any:
    """Return an httpx2 AsyncBaseTransport that retries transient HTTP errors."""
    import httpx2

    class _RetryTransport(httpx2.AsyncBaseTransport):
        def __init__(self, wrapped: httpx2.AsyncBaseTransport) -> None:
            self._inner = wrapped

        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            is_streaming = False
            try:
                body = request.content or b""
            except httpx2.RequestNotRead:
                body = b""
                is_streaming = True
            is_tool_call = _is_non_retryable_post(request, body)
            non_retryable = is_tool_call or is_streaming
            for attempt in range(max_retries + 1):
                try:
                    response = await self._inner.handle_async_request(request)
                except httpx2.ConnectError:
                    if is_streaming or attempt >= max_retries:
                        raise
                    await asyncio.sleep(base_delay * (2**attempt))
                    continue
                except httpx2.ReadTimeout:
                    if non_retryable or attempt >= max_retries:
                        raise
                    await asyncio.sleep(base_delay * (2**attempt))
                    continue

                if non_retryable or response.status_code not in _RETRYABLE_STATUS_CODES or attempt >= max_retries:
                    return response
                await response.aclose()
                await asyncio.sleep(base_delay * (2**attempt))
            raise AssertionError("unreachable")

        async def aclose(self) -> None:
            await self._inner.aclose()

    return _RetryTransport(inner if inner is not None else httpx2.AsyncHTTPTransport())


def _build_mcp_http_client(
    *,
    headers: dict[str, str] | None = None,
    auth: Any = None,
    max_retries: int = 2,
    base_delay: float = 0.5,
) -> Any:
    """Build an httpx2 AsyncClient with retries that preserves env proxy routing.

    Passing ``transport=...`` directly to ``httpx2.AsyncClient`` disables
    ``HTTP_PROXY``/``HTTPS_PROXY``/``ALL_PROXY`` resolution (breaking sandboxes
    like Anthropic ``sandbox-runtime`` and Nono's network proxy). Constructing
    the default client first and wrapping its transport and proxy mounts keeps
    both retries and sandbox proxy routing intact.
    """
    import httpx2

    client = httpx2.AsyncClient(
        headers=headers or None,
        auth=auth,
        timeout=httpx2.Timeout(30.0, read=300.0),
    )
    if hasattr(client, "_transport"):
        client._transport = _build_retry_transport(
            max_retries=max_retries,
            base_delay=base_delay,
            inner=client._transport,
        )
    mounts = getattr(client, "_mounts", None)
    if isinstance(mounts, dict):
        for pattern, mount_transport in list(mounts.items()):
            if mount_transport is not None:
                mounts[pattern] = _build_retry_transport(
                    max_retries=max_retries,
                    base_delay=base_delay,
                    inner=mount_transport,
                )
    return client


class _StderrRingProtocol(asyncio.Protocol):
    """Collects child stderr bytes from a read pipe into a bounded ring buffer."""

    def __init__(self, buf: bytearray, max_bytes: int) -> None:
        self._buf = buf
        self._max_bytes = max_bytes

    def data_received(self, data: bytes) -> None:
        if not data:
            return
        if len(data) >= self._max_bytes:
            self._buf[:] = data[-self._max_bytes :]
            return
        self._buf.extend(data)
        overflow = len(self._buf) - self._max_bytes
        if overflow > 0:
            del self._buf[:overflow]


class _BoundedStderrCapture:
    """In-memory bounded pipe for stdio MCP server stderr (zero disk usage)."""

    def __init__(self, max_bytes: int = _STDERR_RING_MAX_BYTES) -> None:
        self._max_bytes = max(1, int(max_bytes))
        self._buf = bytearray()
        self._transport: asyncio.ReadTransport | None = None
        self._r_file: Any = None
        self.writer: Any = None
        self._closed = False

    async def start(self) -> Any:
        r_fd, w_fd = os.pipe()
        try:
            self._r_file = os.fdopen(r_fd, "rb", 0)
            self.writer = os.fdopen(w_fd, "w", encoding="utf-8", errors="replace")
        except BaseException:
            if self._r_file is not None:
                with contextlib.suppress(OSError):
                    self._r_file.close()
                self._r_file = None
            else:
                with contextlib.suppress(OSError):
                    os.close(r_fd)
            if self.writer is not None:
                with contextlib.suppress(OSError):
                    self.writer.close()
                self.writer = None
            else:
                with contextlib.suppress(OSError):
                    os.close(w_fd)
            raise
        loop = asyncio.get_running_loop()
        try:
            self._transport, _ = await loop.connect_read_pipe(
                lambda: _StderrRingProtocol(self._buf, self._max_bytes),
                self._r_file,
            )
        except BaseException:
            if self.writer is not None:
                with contextlib.suppress(OSError):
                    self.writer.close()
                self.writer = None
            if self._r_file is not None:
                with contextlib.suppress(OSError):
                    self._r_file.close()
                self._r_file = None
            raise
        return self.writer

    def _drain_nonblocking(self) -> None:
        if self._closed or self._r_file is None:
            return
        try:
            fd = self._r_file.fileno()
        except OSError, ValueError:
            return
        for _ in range(16):
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError, OSError:
                break
            if not chunk:
                break
            if len(chunk) >= self._max_bytes:
                self._buf[:] = chunk[-self._max_bytes :]
            else:
                self._buf.extend(chunk)
                overflow = len(self._buf) - self._max_bytes
                if overflow > 0:
                    del self._buf[:overflow]

    def tail(
        self,
        *,
        max_bytes: int = _STDERR_TAIL_MAX_BYTES,
        max_lines: int = _STDERR_TAIL_MAX_LINES,
    ) -> str:
        self._drain_nonblocking()
        if not self._buf:
            return ""
        raw = bytes(self._buf[-max_bytes:]) if max_bytes > 0 else bytes(self._buf)
        text = raw.decode("utf-8", errors="replace")
        lines = [line.rstrip() for line in text.splitlines() if line.strip()]
        return "\n".join(lines[-max_lines:])

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.writer is not None:
            with contextlib.suppress(OSError):
                self.writer.close()
            self.writer = None
        if self._transport is not None:
            with contextlib.suppress(Exception):
                self._transport.close()
            self._transport = None
        if self._r_file is not None:
            with contextlib.suppress(OSError):
                self._r_file.close()
            self._r_file = None


def _read_stderr_tail(
    fh: Any,
    *,
    max_bytes: int = _STDERR_TAIL_MAX_BYTES,
    max_lines: int = _STDERR_TAIL_MAX_LINES,
) -> str:
    """Read the last non-empty lines from a stdio MCP stderr capture."""
    if fh is None:
        return ""
    if isinstance(fh, _BoundedStderrCapture):
        return fh.tail(max_bytes=max_bytes, max_lines=max_lines)
    if getattr(fh, "closed", True):
        return ""
    try:
        fh.flush()
        fh.seek(0, os.SEEK_END)
        size = int(fh.tell())
        if size <= 0:
            return ""
        fh.seek(max(0, size - max_bytes))
        text = str(fh.read())
    except OSError, ValueError:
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
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._invalidate_pending_gen: int | None = None
        loop = asyncio.get_running_loop()
        self._ready: asyncio.Future[Any] = loop.create_future()
        self._owner_task: asyncio.Task[None] = asyncio.create_task(self._run(), name=f"mcp-server-{server}")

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
                merged_env.update({str(k): expand_env_vars(str(v), merged_env) for k, v in spec["env"].items()})
            params = StdioServerParameters(
                command=str(spec["command"]),
                args=[str(a) for a in spec.get("args", [])],
                env=merged_env,
                cwd=str(spec["cwd"]) if spec.get("cwd") else str(self._cwd),
            )
            capture = _BoundedStderrCapture()
            errlog = await capture.start()
            stack.callback(capture.close)
            self._errlog = capture
            read_stream, write_stream = await stack.enter_async_context(stdio_client(params, errlog=errlog))
        elif "url" in spec:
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
                _build_mcp_http_client(
                    headers=headers or None,
                    auth=auth,
                )
            )
            streams = await stack.enter_async_context(streamable_http_client(url, http_client=http_client))
            read_stream, write_stream = streams[0], streams[1]
        else:
            raise ValueError(f"MCP server {server!r} must define either 'command' or 'url'")

        async def _flush_invalidation() -> None:
            while self._invalidate_pending_gen is not None:
                gen = self._invalidate_pending_gen
                self._invalidate_pending_gen = None
                await asyncio.to_thread(invalidate_mcp_tool_cache, server, generation=gen)

        async def _on_message(message: Any) -> None:
            root_msg = getattr(message, "root", message)
            if getattr(root_msg, "method", None) == "notifications/tools/list_changed":
                gen = mark_mcp_tool_cache_dirty(server)
                was_pending = self._invalidate_pending_gen is not None
                self._invalidate_pending_gen = gen
                if not was_pending:
                    task = asyncio.create_task(_flush_invalidation())
                    self._bg_tasks.add(task)
                    task.add_done_callback(self._bg_tasks.discard)

        session_kwargs: dict[str, Any] = {}
        if "message_handler" in inspect.signature(ClientSession).parameters:
            session_kwargs["message_handler"] = _on_message
        session = await stack.enter_async_context(ClientSession(read_stream, write_stream, **session_kwargs))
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
