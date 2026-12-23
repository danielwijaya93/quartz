"""Unit tests for the AgentMail channel adapter."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import httpx2
import pytest

from quartz.channels.agentmail import (
    MAX_INLINE_ATTACHMENT_BYTES,
    AgentMailAdapter,
    load_api_key,
    parse_agentmail_message,
)
from quartz.channels.types import InboundAttachment, InboundMessage, OutboundAttachment, OutboundReply
from quartz.channels.ws_client import WebSocketClosed, WebSocketError


class _FakeWebSocket:
    def __init__(self, events: list[Any], *, fail_with: Exception | None = None) -> None:
        self._events = list(events)
        self._fail_with = fail_with
        self.sent: list[Any] = []
        self.closed = False

    async def send_json(self, payload: Any) -> None:
        self.sent.append(payload)

    async def recv_json(self) -> Any:
        if self._events:
            return self._events.pop(0)
        if self._fail_with is not None:
            raise self._fail_with
        await asyncio.sleep(10)
        return {}

    async def close(self) -> None:
        self.closed = True


def test_load_api_key_priority_and_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = tmp_path / "missing.key"
    monkeypatch.delenv("AGENTMAIL_API_KEY", raising=False)
    with pytest.raises(ValueError, match="AgentMail API key not found"):
        load_api_key(api_key_file=missing)

    monkeypatch.setenv("AGENTMAIL_API_KEY", "from-env")
    assert load_api_key(api_key_file=missing) == "from-env"

    key_file = tmp_path / "agentmail.key"
    key_file.write_text("  from-file  \n", encoding="utf-8")
    key_file.chmod(0o600)
    assert load_api_key(api_key_file=key_file) == "from-file"
    assert load_api_key(api_key="explicit", api_key_file=key_file) == "explicit"


def test_parse_agentmail_message_snake_and_camel_case() -> None:
    snake = parse_agentmail_message(
        {
            "thread_id": "t-1",
            "message_id": "m-1",
            "from_": "Alice <Alice@Example.com>",
            "subject": "Hello",
            "text": "Full body\n> quoted",
            "extracted_text": "Full body",
            "timestamp": "2026-01-01T00:00:00Z",
            "labels": ["received", "unread"],
            "headers": {"Message-ID": "<1@example.com>"},
            "attachments": [
                {
                    "attachment_id": "a-1",
                    "filename": "report.pdf",
                    "content_type": "application/pdf",
                    "size": 123,
                    "download_url": "https://cdn.example.com/report.pdf",
                }
            ],
        }
    )
    assert snake.thread_id == "t-1"
    assert snake.message_id == "m-1"
    assert snake.sender == "alice@example.com"
    assert snake.sender_name == "Alice"
    assert snake.text == "Full body"
    assert snake.raw_text == "Full body\n> quoted"
    assert snake.headers == {"message-id": "<1@example.com>"}
    assert snake.is_authenticated is True
    assert snake.is_spam is False
    assert len(snake.attachments) == 1
    assert snake.attachments[0].attachment_id == "a-1"

    camel = parse_agentmail_message(
        {
            "threadId": "t-2",
            "messageId": "m-2",
            "from": "bob@example.com",
            "text": "Body only",
            "extractedText": "",
            "createdAt": "2026-01-02T00:00:00Z",
            "labels": ["spam", "unauthenticated"],
            "attachments": [
                {
                    "attachmentId": "a-2",
                    "filename": "notes.txt",
                    "contentType": "text/plain",
                    "downloadUrl": "https://cdn.example.com/notes.txt",
                }
            ],
        }
    )
    assert camel.thread_id == "t-2"
    assert camel.message_id == "m-2"
    assert camel.sender == "bob@example.com"
    assert camel.sender_name is None
    assert camel.text == "Body only"
    assert camel.is_spam is True
    assert camel.is_authenticated is False
    assert camel.attachments[0].content_type == "text/plain"


async def test_catch_up_orders_oldest_skips_sent_and_hydrates() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raw_path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        if raw_path == "/v0/inboxes/bot%40example.com/messages":
            return httpx2.Response(
                200,
                json={
                    "messages": [
                        {
                            "thread_id": "t-2",
                            "message_id": "m-new",
                            "from": "alice@example.com",
                            "timestamp": "2026-01-01T00:02:00Z",
                            "labels": ["received"],
                        },
                        {
                            "thread_id": "t-sent",
                            "message_id": "m-sent",
                            "from": "bot@example.com",
                            "text": "Outgoing",
                            "timestamp": "2026-01-01T00:01:30Z",
                            "labels": ["sent"],
                        },
                        {
                            "thread_id": "t-1",
                            "message_id": "m-old",
                            "from": "alice@example.com",
                            "text": "First",
                            "timestamp": "2026-01-01T00:01:00Z",
                            "labels": ["received"],
                        },
                    ]
                },
            )
        if raw_path == "/v0/inboxes/bot%40example.com/messages/m-new":
            return httpx2.Response(
                200,
                json={
                    "thread_id": "t-2",
                    "message_id": "m-new",
                    "from": "alice@example.com",
                    "text": "Hydrated body",
                    "timestamp": "2026-01-01T00:02:00Z",
                    "labels": ["received"],
                },
            )
        return httpx2.Response(404)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = AgentMailAdapter(inbox_id="bot@example.com", api_key="k", http_client=client)
    received: list[InboundMessage] = []

    async def on_message(msg: InboundMessage) -> None:
        received.append(msg)

    try:
        count = await adapter.catch_up(on_message)
    finally:
        await adapter.close()
        await client.aclose()

    assert count == 2
    assert [m.message_id for m in received] == ["m-old", "m-new"]
    assert received[1].text == "Hydrated body"


async def test_start_subscribes_dispatches_and_reconnects_with_catch_up() -> None:
    ws1 = _FakeWebSocket(
        [
            {"type": "subscribed"},
            {
                "type": "message_received",
                "message": {
                    "thread_id": "t-1",
                    "message_id": "m-1",
                    "from": "alice@example.com",
                    "text": "hi 1",
                },
            },
            {
                "event_type": "message.received",
                "message": {
                    "thread_id": "t-1",
                    "message_id": "m-2",
                    "from": "alice@example.com",
                    "text": "hi 2",
                },
            },
        ],
        fail_with=WebSocketClosed(1006, "drop"),
    )
    ws2 = _FakeWebSocket([{"type": "subscribed"}])
    sockets = [ws1, ws2]
    connect_calls = 0

    async def fake_connect(url: str, *, headers: dict[str, str] | None = None) -> _FakeWebSocket:
        nonlocal connect_calls
        assert headers == {"Authorization": "Bearer key-123"}
        ws = sockets[connect_calls]
        connect_calls += 1
        return ws

    catchup_hits = 0

    def http_handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal catchup_hits
        catchup_hits += 1
        return httpx2.Response(
            200,
            json={
                "messages": [
                    {
                        "thread_id": "t-1",
                        "message_id": "m-caught-up",
                        "from": "alice@example.com",
                        "text": "missed while offline",
                        "labels": ["received"],
                    }
                ]
            },
        )

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(http_handler))
    adapter = AgentMailAdapter(
        inbox_id="bot@example.com",
        api_key="key-123",
        http_client=client,
        ws_connect=fake_connect,
        reconnect_base_s=0.01,
        reconnect_max_s=0.02,
    )
    received: list[str] = []

    async def on_message(msg: InboundMessage) -> None:
        received.append(msg.message_id)
        if msg.message_id == "m-caught-up":
            await adapter.close()

    await asyncio.wait_for(adapter.start(on_message), timeout=2.0)
    await client.aclose()

    assert ws1.sent == [{"type": "subscribe", "inbox_ids": ["bot@example.com"]}]
    assert ws2.sent == [{"type": "subscribe", "inbox_ids": ["bot@example.com"]}]
    assert catchup_hits == 1
    assert received == ["m-1", "m-2", "m-caught-up"]


async def test_send_reply_in_thread_and_fallback_send(tmp_path: Path) -> None:
    att_file = tmp_path / "out.txt"
    att_file.write_bytes(b"hello attachment")
    requests: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        raw_path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        requests.append((raw_path, json.loads(request.content.decode("utf-8"))))
        return httpx2.Response(200, json={"message_id": f"sent-{len(requests)}"})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = AgentMailAdapter(inbox_id="bot@example.com", api_key="k", http_client=client)

    try:
        id1 = await adapter.send_reply(
            OutboundReply(
                thread_id="t-1",
                in_reply_to="m-1",
                text="Reply body",
                html="<p>Reply body</p>",
                attachments=(OutboundAttachment(path=att_file, filename="out.txt", content_type="text/plain"),),
            )
        )
        id2 = await adapter.send_reply(
            OutboundReply(
                thread_id="t-2",
                in_reply_to=None,
                text="Fresh message",
                recipient="alice@example.com",
                subject="Subject line",
            )
        )
    finally:
        await adapter.close()
        await client.aclose()

    assert id1 == "sent-1"
    assert id2 == "sent-2"
    assert requests[0][0] == "/v0/inboxes/bot%40example.com/messages/m-1/reply"
    assert "reply_all" not in requests[0][1]
    assert "html" in requests[0][1]
    assert requests[0][1]["attachments"][0]["content"] == base64.b64encode(b"hello attachment").decode("ascii")
    assert requests[1][0] == "/v0/inboxes/bot%40example.com/messages/send"
    assert requests[1][1]["to"] == "alice@example.com"
    assert requests[1][1]["subject"] == "Subject line"
    assert "html" not in requests[1][1]


async def test_download_attachment_raw_json_and_path_sanitization(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/attachments/a-raw"):
            return httpx2.Response(200, content=b"raw-bytes", headers={"content-type": "application/octet-stream"})
        if request.url.path.endswith("/attachments/a-json"):
            return httpx2.Response(200, json={"download_url": "https://cdn.example.com/file.bin"})
        if str(request.url) == "https://cdn.example.com/file.bin":
            return httpx2.Response(200, content=b"redirected-bytes")
        return httpx2.Response(404)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = AgentMailAdapter(inbox_id="bot@example.com", api_key="k", http_client=client)
    msg = InboundMessage(
        channel="email",
        thread_id="t-1",
        message_id="m-1",
        sender="alice@example.com",
        sender_name=None,
        subject="Files",
        text="",
        raw_text="",
        timestamp="",
    )

    try:
        p1 = await adapter.download_attachment(
            msg,
            InboundAttachment(attachment_id="a-raw", filename="../../evil.txt"),
            tmp_path,
        )
        p2 = await adapter.download_attachment(
            msg,
            InboundAttachment(attachment_id="a-json", filename="dir\\nested.bin"),
            tmp_path,
        )
    finally:
        await adapter.close()
        await client.aclose()

    assert p1 == tmp_path / "evil.txt"
    assert p1.read_bytes() == b"raw-bytes"
    assert p2 == tmp_path / "nested.bin"
    assert p2.read_bytes() == b"redirected-bytes"


async def test_catch_up_paginates_and_skips_known_hydration() -> None:
    hydrated_ids: list[str] = []
    seen_page_tokens: list[str | None] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        raw_path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        if raw_path == "/v0/inboxes/bot%40example.com/messages":
            token = request.url.params.get("page_token")
            seen_page_tokens.append(token)
            if token is None:
                items = [
                    {
                        "thread_id": "t-1",
                        "message_id": f"m-{i:02d}",
                        "from": "alice@example.com",
                        "timestamp": f"2026-01-01T00:{i:02d}:00Z",
                        "labels": ["received"],
                    }
                    for i in range(50)
                ]
                return httpx2.Response(200, json={"messages": items, "next_page_token": "page-2"})
            items = [
                {
                    "thread_id": "t-2",
                    "message_id": "m-50",
                    "from": "alice@example.com",
                    "timestamp": "2026-01-01T01:00:00Z",
                    "labels": ["received"],
                },
                {
                    "thread_id": "t-2",
                    "message_id": "m-51",
                    "from": "alice@example.com",
                    "timestamp": "2026-01-01T01:01:00Z",
                    "labels": ["received"],
                },
            ]
            return httpx2.Response(200, json={"messages": items})

        if raw_path.startswith("/v0/inboxes/bot%40example.com/messages/"):
            msg_id = raw_path.rsplit("/", 1)[-1]
            hydrated_ids.append(msg_id)
            return httpx2.Response(
                200,
                json={
                    "thread_id": "t-2",
                    "message_id": msg_id,
                    "from": "alice@example.com",
                    "text": f"body for {msg_id}",
                    "timestamp": "2026-01-01T01:00:00Z",
                    "labels": ["received"],
                },
            )
        return httpx2.Response(404)

    known = {f"m-{i:02d}" for i in range(49)} | {"m-50"}
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = AgentMailAdapter(inbox_id="bot@example.com", api_key="k", http_client=client)
    adapter.set_known_check(lambda msg_id: msg_id in known)
    received: list[InboundMessage] = []

    async def on_message(msg: InboundMessage) -> None:
        received.append(msg)

    try:
        count = await adapter.catch_up(on_message)
    finally:
        await adapter.close()
        await client.aclose()

    assert seen_page_tokens == [None, "page-2"]
    assert hydrated_ids == ["m-49", "m-51"]
    assert count == 2
    assert [m.message_id for m in received] == ["m-49", "m-51"]
    assert received[1].text == "body for m-51"


async def test_send_reply_hygiene_recipient_pin_oversized_note_and_retry(tmp_path: Path) -> None:
    big_file = tmp_path / "big.bin"
    big_file.write_bytes(b"x" * (MAX_INLINE_ATTACHMENT_BYTES + 1))

    attempts = 0
    captured: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        captured.append(json.loads(request.content.decode("utf-8")))
        if attempts < 3:
            return httpx2.Response(503, json={"error": "temporary"})
        return httpx2.Response(200, json={"message_id": "sent-ok"})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = AgentMailAdapter(
        inbox_id="bot@example.com",
        api_key="k",
        http_client=client,
        send_retry_attempts=3,
        send_retry_base_s=0.0,
    )
    try:
        msg_id = await adapter.send_reply(
            OutboundReply(
                thread_id="t-1",
                in_reply_to="m-1",
                recipient="alice@example.com",
                text="Here is the file.",
                html=None,
                attachments=(
                    OutboundAttachment(path=big_file, filename="big.bin", content_type="application/octet-stream"),
                ),
            )
        )
    finally:
        await adapter.close()
        await client.aclose()

    assert msg_id == "sent-ok"
    assert attempts == 3
    body = captured[-1]
    assert "html" not in body
    assert "reply_all" not in body
    assert body["to"] == ["alice@example.com"]
    assert "attachments" not in body
    assert "Skipped attachment 'big.bin'" in body["text"]


async def test_send_reply_attachment_only_fallback_text(tmp_path: Path) -> None:
    att = tmp_path / "note.txt"
    att.write_bytes(b"hi")
    captured: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx2.Response(200, json={"message_id": "sent-att"})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = AgentMailAdapter(inbox_id="bot@example.com", api_key="k", http_client=client)
    try:
        await adapter.send_reply(
            OutboundReply(
                thread_id="t-1",
                in_reply_to="m-1",
                recipient="alice@example.com",
                text="",
                html=None,
                attachments=(OutboundAttachment(path=att, filename="note.txt", content_type="text/plain"),),
            )
        )
    finally:
        await adapter.close()
        await client.aclose()

    assert captured[0]["text"] == "(See attached file(s).)"
    assert "html" not in captured[0]


async def test_real_payload_angle_bracket_id_date_html_and_filename_collisions(tmp_path: Path) -> None:
    angle_id = "<CABc+1/2@mail.gmail.com>"
    parsed = parse_agentmail_message(
        {
            "thread_id": "t-real",
            "messageId": angle_id,
            "from": "Alice <alice@example.com>",
            "subject": "HTML only",
            "date": "2026-03-01T12:00:00Z",
            "extracted_html": "<style>.x{color:red}</style><script>alert(1)</script><p>Hello</p><div>World<br>Line 2</div>",
        }
    )
    assert parsed.message_id == angle_id
    assert parsed.timestamp == "2026-03-01T12:00:00Z"
    assert "alert(1)" not in parsed.text
    assert ".x{color:red}" not in parsed.text
    assert "Hello" in parsed.text
    assert "World\nLine 2" in parsed.text

    requested_paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        raw_path = request.url.raw_path.decode("ascii")
        requested_paths.append(raw_path)
        return httpx2.Response(
            200,
            content=raw_path.rsplit("/", 1)[-1].encode("ascii"),
            headers={"content-type": "image/png"},
        )

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = AgentMailAdapter(inbox_id="bot@example.com", api_key="k", http_client=client)
    saved: list[Path] = []
    try:
        for att_id in ("att-1", "att-2", "att-3"):
            p = await adapter.download_attachment(
                parsed,
                InboundAttachment(attachment_id=att_id, filename="image.png", content_type="image/png"),
                tmp_path,
            )
            assert p is not None
            saved.append(p)
    finally:
        await adapter.close()
        await client.aclose()

    assert len({p.name for p in saved}) == 3
    assert "%3CCABc%2B1%2F2%40mail.gmail.com%3E" in requested_paths[0]
    assert [p.read_bytes() for p in saved] == [b"att-1", b"att-2", b"att-3"]


async def test_download_attachment_rejects_oversized_inbound(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            content=b"0123456789ABCDEF",
            headers={"content-type": "application/octet-stream", "content-length": "16"},
        )

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = AgentMailAdapter(
        inbox_id="bot@example.com",
        api_key="k",
        http_client=client,
        max_inbound_attachment_bytes=8,
    )
    msg = InboundMessage(
        channel="email",
        thread_id="t-1",
        message_id="m-1",
        sender="alice@example.com",
        sender_name=None,
        subject="Huge",
        text="",
        raw_text="",
        timestamp="",
    )
    try:
        result = await adapter.download_attachment(
            msg,
            InboundAttachment(attachment_id="a-big", filename="huge.bin"),
            tmp_path,
        )
    finally:
        await adapter.close()
        await client.aclose()

    assert result is None
    assert list(tmp_path.iterdir()) == []


async def test_ws_ping_replies_pong_and_hydrates_missing_body() -> None:
    ws = _FakeWebSocket(
        [
            {"type": "subscribed"},
            {"type": "ping"},
            {"type": "error", "message": "transient notice"},
            {
                "type": "message_received",
                "message": {
                    "thread_id": "t-ws",
                    "message_id": "m-ws-1",
                    "from": "alice@example.com",
                },
            },
        ]
    )

    async def fake_connect(url: str, *, headers: dict[str, str] | None = None) -> _FakeWebSocket:
        return ws

    def http_handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/messages/m-ws-1"):
            return httpx2.Response(
                200,
                json={
                    "thread_id": "t-ws",
                    "message_id": "m-ws-1",
                    "from": "alice@example.com",
                    "text": "hydrated via REST",
                },
            )
        return httpx2.Response(404)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(http_handler))
    adapter = AgentMailAdapter(
        inbox_id="bot@example.com",
        api_key="k",
        http_client=client,
        ws_connect=fake_connect,
    )
    received: list[InboundMessage] = []

    async def on_message(msg: InboundMessage) -> None:
        received.append(msg)
        await adapter.close()

    await asyncio.wait_for(adapter.start(on_message), timeout=2.0)
    await client.aclose()

    assert {"type": "pong"} in ws.sent
    assert len(received) == 1
    assert received[0].text == "hydrated via REST"


async def test_ws_handshake_error_reconnects() -> None:
    ws_ok = _FakeWebSocket(
        [
            {"type": "subscribed"},
            {
                "type": "message_received",
                "message": {
                    "thread_id": "t-1",
                    "message_id": "m-after-err",
                    "from": "alice@example.com",
                    "text": "recovered",
                },
            },
        ]
    )
    attempts = 0

    async def fake_connect(url: str, *, headers: dict[str, str] | None = None) -> _FakeWebSocket:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise WebSocketError("WebSocket handshake read failed: EOF")
        return ws_ok

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json={"messages": []})))
    adapter = AgentMailAdapter(
        inbox_id="bot@example.com",
        api_key="k",
        http_client=client,
        ws_connect=fake_connect,
        reconnect_base_s=0.01,
        reconnect_max_s=0.02,
    )
    received: list[str] = []

    async def on_message(msg: InboundMessage) -> None:
        received.append(msg.message_id)
        await adapter.close()

    await asyncio.wait_for(adapter.start(on_message), timeout=2.0)
    await client.aclose()

    assert attempts == 2
    assert received == ["m-after-err"]
