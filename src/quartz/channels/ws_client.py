"""Minimal RFC 6455 async WebSocket client built on Python stdlib asyncio."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import ssl
import struct
from collections.abc import Mapping
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "AsyncWebSocketClient",
    "WebSocketClosed",
    "WebSocketError",
]

logger = logging.getLogger(__name__)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_HEADER_BYTES = 64 * 1024
_MAX_FRAME_BYTES = 16 * 1024 * 1024

_OP_CONT = 0x0
_OP_TEXT = 0x1
_OP_BINARY = 0x2
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA


class WebSocketError(Exception):
    """Raised on WebSocket protocol, framing, or connection errors."""


class WebSocketClosed(WebSocketError):
    """Raised when the remote peer closes the WebSocket connection."""

    def __init__(self, code: int | None = None, reason: str = "") -> None:
        self.code = code
        self.reason = reason
        detail = f"code={code}" if code is not None else "no code"
        msg = f"WebSocket closed ({detail}): {reason}" if reason else f"WebSocket closed ({detail})"
        super().__init__(msg)


def _compute_accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _mask_bytes(payload: bytes, mask_key: bytes) -> bytes:
    if not payload:
        return b""
    key_stream = (mask_key * ((len(payload) + 3) // 4))[: len(payload)]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(key_stream, "big")).to_bytes(len(payload), "big")


def _encode_frame(opcode: int, payload: bytes, *, masked: bool = True) -> bytes:
    first_byte = 0x80 | (opcode & 0x0F)
    length = len(payload)
    mask_bit = 0x80 if masked else 0x00

    header = bytearray([first_byte])
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))

    if not masked:
        return bytes(header) + payload
    mask_key = os.urandom(4)
    header.extend(mask_key)
    return bytes(header) + _mask_bytes(payload, mask_key)


def _decode_close_payload(payload: bytes) -> tuple[int | None, str]:
    if len(payload) < 2:
        return None, ""
    code = struct.unpack("!H", payload[:2])[0]
    reason = payload[2:].decode("utf-8", errors="replace")
    return code, reason


def _build_handshake_request(
    *,
    host_header: str,
    target: str,
    client_key: str,
    headers: Mapping[str, str] | None = None,
) -> bytes:
    base_headers: dict[str, str] = {
        "host": host_header,
        "upgrade": "websocket",
        "connection": "Upgrade",
        "sec-websocket-key": client_key,
        "sec-websocket-version": "13",
    }
    ordered: list[tuple[str, str]] = [
        ("Host", base_headers["host"]),
        ("Upgrade", base_headers["upgrade"]),
        ("Connection", base_headers["connection"]),
        ("Sec-WebSocket-Key", base_headers["sec-websocket-key"]),
        ("Sec-WebSocket-Version", base_headers["sec-websocket-version"]),
    ]
    if headers:
        for name, value in headers.items():
            if name.lower() in base_headers:
                continue
            ordered.append((name, value))

    lines = [f"GET {target} HTTP/1.1"]
    lines.extend(f"{name}: {value}" for name, value in ordered)
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


async def _read_http_headers(reader: asyncio.StreamReader) -> tuple[int, dict[str, str]]:
    buf = bytearray()
    try:
        while b"\r\n\r\n" not in buf:
            chunk = await reader.readuntil(b"\r\n")
            buf.extend(chunk)
            if len(buf) > _MAX_HEADER_BYTES:
                raise WebSocketError("WebSocket handshake response headers exceed limit")
            if buf.endswith(b"\r\n\r\n"):
                break
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError) as exc:
        raise WebSocketError(f"WebSocket handshake read failed: {exc}") from exc

    raw_text = bytes(buf).decode("latin-1")
    lines = [line for line in raw_text.split("\r\n") if line]
    if not lines:
        raise WebSocketError("Empty WebSocket handshake response")

    parts = lines[0].split(" ", 2)
    if len(parts) < 2 or not parts[1].isdigit():
        raise WebSocketError(f"Malformed HTTP status line in WebSocket handshake: {lines[0]!r}")
    status_code = int(parts[1])

    resp_headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        resp_headers[k.strip().lower()] = v.strip()
    return status_code, resp_headers


def _parse_ws_url(url: str) -> tuple[str, int, str, bool]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"ws", "wss"}:
        raise WebSocketError(f"Unsupported WebSocket scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise WebSocketError(f"WebSocket URL missing host: {url!r}")
    use_tls = scheme == "wss"
    port = parsed.port or (443 if use_tls else 80)
    path = parsed.path or "/"
    target = f"{path}?{parsed.query}" if parsed.query else path
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    default_port = 443 if use_tls else 80
    host_header = host if port == default_port else f"{host}:{port}"
    return host_header, port, target, use_tls


class AsyncWebSocketClient:
    """Pure-stdlib async RFC 6455 WebSocket client."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        ping_interval: float = 30.0,
        pong_timeout: float = 15.0,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._write_lock = asyncio.Lock()
        self._ping_interval = ping_interval
        self._pong_timeout = pong_timeout
        self._pong_event = asyncio.Event()
        self._recv_queue: asyncio.Queue[str | BaseException] = asyncio.Queue()
        self._closed = False
        self._reader_task: asyncio.Task[None] = asyncio.create_task(self._reader_loop(), name="quartz-ws-reader")
        self._ping_task: asyncio.Task[None] | None = None
        if ping_interval > 0:
            self._ping_task = asyncio.create_task(self._keepalive_loop(), name="quartz-ws-ping")

    @classmethod
    async def connect(
        cls,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        connect_timeout: float = 15.0,
        ping_interval: float = 30.0,
        pong_timeout: float = 15.0,
    ) -> AsyncWebSocketClient:
        host_header, port, target, use_tls = _parse_ws_url(url)
        parsed = urlsplit(url)
        connect_host = parsed.hostname or ""
        ssl_ctx = ssl.create_default_context() if use_tls else None

        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(connect_host, port, ssl=ssl_ctx),
            timeout=connect_timeout,
        )
        try:
            client_key = base64.b64encode(os.urandom(16)).decode("ascii")
            request = _build_handshake_request(
                host_header=host_header,
                target=target,
                client_key=client_key,
                headers=headers,
            )
            writer.write(request)
            await asyncio.wait_for(writer.drain(), timeout=connect_timeout)

            status_code, resp_headers = await asyncio.wait_for(
                _read_http_headers(reader),
                timeout=connect_timeout,
            )
            if status_code != 101:
                raise WebSocketError(f"WebSocket handshake failed with HTTP {status_code}")

            expected_accept = _compute_accept_key(client_key)
            actual_accept = resp_headers.get("sec-websocket-accept", "")
            if actual_accept != expected_accept:
                raise WebSocketError("WebSocket handshake failed: invalid Sec-WebSocket-Accept header")
        except BaseException:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
            raise

        return cls(reader, writer, ping_interval=ping_interval, pong_timeout=pong_timeout)

    async def __aenter__(self) -> AsyncWebSocketClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    def _force_close_transport(self) -> None:
        with suppress(OSError):
            self._writer.close()
        transport = getattr(self._writer, "transport", None)
        if transport is not None and hasattr(transport, "abort"):
            with suppress(OSError):
                transport.abort()

    async def _keepalive_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(self._ping_interval)
                if self._closed:
                    return
                self._pong_event.clear()
                await self.send_ping()
                if self._pong_timeout > 0:
                    await asyncio.wait_for(self._pong_event.wait(), timeout=self._pong_timeout)
        except asyncio.CancelledError:
            return
        except (TimeoutError, OSError, WebSocketError) as exc:
            logger.warning("WebSocket keepalive failed (%s); closing transport", exc)
            err = exc if isinstance(exc, WebSocketError) else WebSocketClosed(None, f"keepalive failed: {exc}")
            self._recv_queue.put_nowait(err)
            self._closed = True
            self._force_close_transport()

    async def _send_frame(self, opcode: int, payload: bytes, *, drain_timeout: float | None = None) -> None:
        if self._closed:
            raise WebSocketClosed(None, "client already closed")
        frame = _encode_frame(opcode, payload, masked=True)
        async with self._write_lock:
            if self._closed:
                raise WebSocketClosed(None, "client already closed")
            self._writer.write(frame)
            if drain_timeout is not None:
                await asyncio.wait_for(self._writer.drain(), timeout=drain_timeout)
            else:
                await self._writer.drain()

    async def send_text(self, text: str) -> None:
        await self._send_frame(_OP_TEXT, text.encode("utf-8"))

    async def send_json(self, payload: Any) -> None:
        await self.send_text(json.dumps(payload))

    async def send_ping(self, payload: bytes = b"") -> None:
        timeout = self._pong_timeout if self._pong_timeout > 0 else 10.0
        await self._send_frame(_OP_PING, payload[:125], drain_timeout=timeout)

    async def send_pong(self, payload: bytes = b"") -> None:
        await self._send_frame(_OP_PONG, payload[:125], drain_timeout=5.0)

    async def _read_exact(self, n: int) -> bytes:
        try:
            return await self._reader.readexactly(n)
        except (asyncio.IncompleteReadError, OSError) as exc:
            raise WebSocketError("Unexpected EOF while reading WebSocket frame") from exc

    async def _read_frame(self) -> tuple[bool, int, bytes]:
        head = await self._read_exact(2)
        fin = bool(head[0] & 0x80)
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F

        if length == 126:
            length = struct.unpack("!H", await self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", await self._read_exact(8))[0]

        if length > _MAX_FRAME_BYTES:
            raise WebSocketError(f"WebSocket frame too large: {length} bytes (max {_MAX_FRAME_BYTES})")

        mask_key = await self._read_exact(4) if masked else b""
        payload = await self._read_exact(length) if length else b""
        if masked:
            payload = _mask_bytes(payload, mask_key)
        return fin, opcode, payload

    async def _handle_control_frame(self, opcode: int, payload: bytes) -> None:
        if opcode == _OP_PING:
            await self.send_pong(payload)
            return
        if opcode == _OP_PONG:
            self._pong_event.set()
            return
        if opcode == _OP_CLOSE:
            code, reason = _decode_close_payload(payload)
            raise WebSocketClosed(code, reason)
        raise WebSocketError(f"Unsupported WebSocket control opcode: {opcode:#x}")

    async def _reader_loop(self) -> None:
        fragments: list[bytes] = []
        total_bytes = 0
        reading_text = False
        try:
            while not self._closed:
                fin, opcode, payload = await self._read_frame()
                if opcode >= 0x8:
                    await self._handle_control_frame(opcode, payload)
                    continue

                if opcode == _OP_TEXT and not reading_text:
                    reading_text = True
                elif opcode == _OP_CONT and reading_text:
                    pass
                elif opcode == _OP_BINARY:
                    raise WebSocketError("Unexpected binary WebSocket frame")
                else:
                    raise WebSocketError(f"Unexpected WebSocket opcode sequence: {opcode:#x}")

                total_bytes += len(payload)
                if total_bytes > _MAX_FRAME_BYTES:
                    raise WebSocketError(f"Assembled WebSocket message too large: {total_bytes} bytes")
                fragments.append(payload)

                if fin:
                    try:
                        text = b"".join(fragments).decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise WebSocketError("Invalid UTF-8 in WebSocket text frame") from exc
                    fragments.clear()
                    total_bytes = 0
                    reading_text = False
                    self._recv_queue.put_nowait(text)
        except asyncio.CancelledError:
            return
        except WebSocketClosed as exc:
            self._recv_queue.put_nowait(exc)
            await self.close(code=exc.code or 1000, reason=exc.reason, _from_reader=True)
        except BaseException as exc:
            self._recv_queue.put_nowait(exc)
            if not self._closed:
                self._closed = True
                self._force_close_transport()

    async def recv_text(self) -> str:
        item = await self._recv_queue.get()
        if isinstance(item, BaseException):
            raise item
        return item

    async def recv_json(self) -> Any:
        return json.loads(await self.recv_text())

    async def close(self, code: int = 1000, reason: str = "", *, _from_reader: bool = False) -> None:
        if self._closed:
            return
        self._closed = True

        ping_task = self._ping_task
        self._ping_task = None
        if ping_task is not None:
            ping_task.cancel()
            with suppress(asyncio.CancelledError):
                await ping_task

        if not _from_reader:
            reader_task = self._reader_task
            if reader_task is not asyncio.current_task() and not reader_task.done():
                reader_task.cancel()
                with suppress(asyncio.CancelledError):
                    await reader_task

        close_payload = struct.pack("!H", code) + reason.encode("utf-8")[:123]
        with suppress(TimeoutError, OSError, WebSocketError):
            frame = _encode_frame(_OP_CLOSE, close_payload, masked=True)
            async with self._write_lock:
                self._writer.write(frame)
                await asyncio.wait_for(self._writer.drain(), timeout=2.0)

        self._writer.close()
        with suppress(TimeoutError, OSError):
            await asyncio.wait_for(self._writer.wait_closed(), timeout=2.0)
        if self._recv_queue.empty():
            self._recv_queue.put_nowait(WebSocketClosed(code, reason))
