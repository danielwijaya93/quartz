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
    AgentMailAdapter,
    load_api_key,
    parse_agentmail_message,
)
from quartz.channels.types import InboundAttachment, InboundMessage, OutboundAttachment, OutboundReply
from quartz.channels.ws_client import WebSocketClosed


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
    assert requests[0][1]["reply_all"] is False
    assert requests[0][1]["attachments"][0]["content"] == base64.b64encode(b"hello attachment").decode("ascii")
    assert requests[1][0] == "/v0/inboxes/bot%40example.com/messages/send"
    assert requests[1][1]["to"] == "alice@example.com"
    assert requests[1][1]["subject"] == "Subject line"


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
