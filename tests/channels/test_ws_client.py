"""Unit tests for the pure-stdlib RFC 6455 AsyncWebSocketClient."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct

import pytest

from quartz.channels.ws_client import (
    AsyncWebSocketClient,
    WebSocketClosed,
    WebSocketError,
)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _server_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    first = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    header = bytearray([first])
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


async def _read_client_frame(reader: asyncio.StreamReader) -> tuple[bool, int, bool, bytes]:
    head = await reader.readexactly(2)
    fin = bool(head[0] & 0x80)
    opcode = head[0] & 0x0F
    masked = bool(head[1] & 0x80)
    length = head[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    mask_key = await reader.readexactly(4) if masked else b""
    payload = await reader.readexactly(length) if length else b""
    if masked:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return fin, opcode, masked, payload


async def _server_handshake(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> dict[str, str]:
    raw = await reader.readuntil(b"\r\n\r\n")
    lines = raw.decode("latin-1").split("\r\n")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    key = headers["sec-websocket-key"]
    accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
    response = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
        "\r\n"
    )
    writer.write(response.encode("latin-1"))
    await writer.drain()
    return headers


async def test_handshake_headers_and_masked_json_roundtrip() -> None:
    seen_headers: dict[str, str] = {}
    seen_frame: tuple[bool, int, bool, bytes] | None = None

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal seen_headers, seen_frame
        try:
            seen_headers = await _server_handshake(reader, writer)
            seen_frame = await _read_client_frame(reader)
            reply = json.dumps({"ok": True, "echo": json.loads(seen_frame[3].decode("utf-8"))})
            writer.write(_server_frame(0x1, reply.encode("utf-8")))
            await writer.drain()
            # Keep open briefly until client closes
            await _read_client_frame(reader)
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        ws = await AsyncWebSocketClient.connect(
            f"ws://127.0.0.1:{port}/v0?test=1",
            headers={"Authorization": "Bearer secret-token"},
            ping_interval=0,
        )
        async with ws:
            await ws.send_json({"type": "subscribe", "inbox_ids": ["agent@example.com"]})
            data = await ws.recv_json()

    assert seen_headers.get("authorization") == "Bearer secret-token"
    assert seen_frame is not None
    fin, opcode, masked, payload = seen_frame
    assert fin is True
    assert opcode == 0x1
    assert masked is True
    assert json.loads(payload.decode("utf-8")) == {"type": "subscribe", "inbox_ids": ["agent@example.com"]}
    assert data == {"ok": True, "echo": {"type": "subscribe", "inbox_ids": ["agent@example.com"]}}


async def test_fragmented_frames_and_auto_pong() -> None:
    got_pong: bytes | None = None

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal got_pong
        try:
            await _server_handshake(reader, writer)
            writer.write(_server_frame(0x9, b"hb-123"))
            writer.write(_server_frame(0x1, b"hello ", fin=False))
            writer.write(_server_frame(0x0, b"world", fin=True))
            await writer.drain()
            _, op, masked, payload = await _read_client_frame(reader)
            assert masked is True
            assert op == 0xA
            got_pong = payload
            # Read close frame
            await _read_client_frame(reader)
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        ws = await AsyncWebSocketClient.connect(f"ws://127.0.0.1:{port}/", ping_interval=0)
        async with ws:
            text = await ws.recv_text()

    assert text == "hello world"
    assert got_pong == b"hb-123"


async def test_server_close_raises_websocket_closed() -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await _server_handshake(reader, writer)
            close_payload = struct.pack("!H", 1001) + b"going away"
            writer.write(_server_frame(0x8, close_payload))
            await writer.drain()
            await _read_client_frame(reader)
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        ws = await AsyncWebSocketClient.connect(f"ws://127.0.0.1:{port}/", ping_interval=0)
        with pytest.raises(WebSocketClosed) as exc_info:
            await ws.recv_text()

    assert exc_info.value.code == 1001
    assert exc_info.value.reason == "going away"


async def test_bad_accept_header_rejected() -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 101 Switching Protocols\r\n"
                b"Upgrade: websocket\r\n"
                b"Connection: Upgrade\r\n"
                b"Sec-WebSocket-Accept: invalid\r\n\r\n"
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        with pytest.raises(WebSocketError, match="Sec-WebSocket-Accept"):
            await AsyncWebSocketClient.connect(f"ws://127.0.0.1:{port}/", ping_interval=0)


async def test_handshake_incomplete_read_raises_websocket_error() -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"HTTP/1.1 101 Switching")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        with pytest.raises(WebSocketError, match="handshake read failed"):
            await AsyncWebSocketClient.connect(f"ws://127.0.0.1:{port}/", ping_interval=0)


async def test_pong_timeout_closes_transport_and_wakes_recv() -> None:
    saw_ping = asyncio.Event()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await _server_handshake(reader, writer)
            _, opcode, _, _ = await _read_client_frame(reader)
            if opcode == 0x9:
                saw_ping.set()
            # Intentionally never send a pong and stay open until aborted.
            await asyncio.sleep(5)
        except (asyncio.IncompleteReadError, OSError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        ws = await AsyncWebSocketClient.connect(
            f"ws://127.0.0.1:{port}/",
            ping_interval=0.05,
            pong_timeout=0.05,
        )
        try:
            with pytest.raises(WebSocketError):
                await asyncio.wait_for(ws.recv_text(), timeout=2.0)
        finally:
            await ws.close()

    assert saw_ping.is_set()
