"""Unit tests for the Stalwart / RFC 8620 & RFC 8621 JMAP channel adapter."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx2
import pytest

from quartz.channels.format import strip_html, strip_quoted_reply
from quartz.channels.jmap import (
    JMAP_CORE_CAPABILITY,
    JMAP_MAIL_CAPABILITY,
    JMAP_SUBMISSION_CAPABILITY,
    JmapAdapter,
    JmapConfig,
    load_password,
    parse_jmap_email,
)
from quartz.channels.types import (
    ChannelAdapter,
    InboundAttachment,
    InboundMessage,
    OutboundAttachment,
    OutboundReply,
)

_BASE_SESSION: dict[str, Any] = {
    "capabilities": {
        JMAP_CORE_CAPABILITY: {},
        JMAP_MAIL_CAPABILITY: {},
        JMAP_SUBMISSION_CAPABILITY: {},
    },
    "primaryAccounts": {
        JMAP_CORE_CAPABILITY: "acc-1",
        JMAP_MAIL_CAPABILITY: "acc-1",
    },
    "apiUrl": "https://mail.example.com/jmap/api",
    "uploadUrl": "https://mail.example.com/jmap/upload/{accountId}/",
    "downloadUrl": "https://mail.example.com/jmap/download/{accountId}/{blobId}/{name}?type={type}",
    "eventSourceUrl": "https://mail.example.com/jmap/eventsource/?types={types}&closeafter={closeafter}&ping={ping}",
}

_MAILBOXES: list[dict[str, Any]] = [
    {"id": "mb-inbox", "name": "Inbox", "role": "inbox"},
    {"id": "mb-sent", "name": "Sent", "role": "sent"},
    {"id": "mb-drafts", "name": "Drafts", "role": "drafts"},
    {"id": "mb-junk", "name": "Junk", "role": "junk"},
]

_IDENTITIES: list[dict[str, Any]] = [
    {"id": "id-other", "email": "alias@example.com", "name": "Alias"},
    {"id": "id-bot", "email": "bot@example.com", "name": "Quartz Bot"},
]


def _bootstrap_responses(method_calls: list[list[Any]]) -> dict[str, Any]:
    responses: list[list[Any]] = []
    for name, _args, call_id in method_calls:
        if name == "Mailbox/get":
            responses.append(["Mailbox/get", {"accountId": "acc-1", "list": _MAILBOXES}, call_id])
        elif name == "Identity/get":
            responses.append(["Identity/get", {"accountId": "acc-1", "list": _IDENTITIES}, call_id])
    return {"methodResponses": responses}


class _AsyncSSEStream(httpx2.AsyncByteStream):
    def __init__(self, chunks: list[bytes], *, fail_with: Exception | None = None, hold_open: bool = False) -> None:
        self._chunks = list(chunks)
        self._fail_with = fail_with
        self._hold_open = hold_open
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            if self.closed:
                return
            yield chunk
        if self._fail_with is not None:
            raise self._fail_with
        if self._hold_open:
            while not self.closed:
                await asyncio.sleep(0.05)

    async def aclose(self) -> None:
        self.closed = True


def test_load_password_priority_perms_and_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    missing = tmp_path / "missing.pw"
    monkeypatch.delenv("QUARTZ_JMAP_PASSWORD", raising=False)
    with pytest.raises(ValueError, match="JMAP password not found"):
        load_password(password_file=missing)

    monkeypatch.setenv("QUARTZ_JMAP_PASSWORD", "from-env")
    assert load_password(password_file=missing) == "from-env"

    pw_file = tmp_path / "jmap.pw"
    pw_file.write_text("  from-file \n", encoding="utf-8")
    pw_file.chmod(0o644)
    with caplog.at_level(logging.WARNING):
        assert load_password(password_file=pw_file) == "from-file"
    assert "chmod 600" in caplog.text

    pw_file.chmod(0o600)
    assert load_password(password_file=pw_file) == "from-file"
    assert load_password(password="explicit", password_file=pw_file) == "explicit"


def test_format_helpers_strip_html_and_quotes() -> None:
    html_text = "<style>.a{}</style><script>bad()</script><p>Hello</p><div>World<br>Line 2</div>"
    plain = strip_html(html_text)
    assert "bad()" not in plain
    assert ".a{}" not in plain
    assert "Hello" in plain
    assert "World\nLine 2" in plain

    quoted = (
        "Thanks, looks good!\n\n"
        "On Tue, Jan 1, 2026 at 12:00 PM Alice <alice@example.com> wrote:\n"
        "> Previous message line 1\n"
        "> Previous message line 2\n"
    )
    assert strip_quoted_reply(quoted) == "Thanks, looks good!"

    outlook = "Approved.\n\n-----Original Message-----\nFrom: Alice\nOld body"
    assert strip_quoted_reply(outlook) == "Approved."

    multiline_attr = (
        "Got it.\n\n"
        "On Wed, Jan 2, 2026 at 10:00 AM\n"
        "Alice <alice@example.com> wrote:\n"
        "> Quoted text"
    )
    assert strip_quoted_reply(multiline_attr) == "Got it."

    only_quote = "> Only quoted content"
    assert strip_quoted_reply(only_quote) == "> Only quoted content"


def test_parse_jmap_email_text_html_attachments_and_spam() -> None:
    raw_plain = {
        "id": "em-1",
        "threadId": "th-1",
        "messageId": ["msg-1@example.com"],
        "inReplyTo": ["<parent-0@example.com>"],
        "references": ["root-0@example.com", "parent-0@example.com"],
        "from": [{"name": "Alice Smith", "email": "Alice@Example.com"}],
        "to": [{"email": "bot@example.com"}],
        "subject": "Quarterly report",
        "receivedAt": "2026-04-01T10:00:00Z",
        "keywords": {"$flagged": True, "$seen": False},
        "mailboxIds": {"mb-inbox": True},
        "headers": [{"name": "X-Custom", "value": "42"}],
        "textBody": [{"partId": "p1", "type": "text/plain"}],
        "bodyValues": {
            "p1": {
                "value": (
                    "Please review.\n\n"
                    "On Tue, Mar 31, 2026 Alice wrote:\n"
                    "> old line\n"
                )
            }
        },
        "attachments": [
            {"blobId": "blob-1", "name": "q1.pdf", "type": "application/pdf", "size": 2048},
        ],
    }
    msg = parse_jmap_email(raw_plain, junk_mailbox_ids=frozenset({"mb-junk"}))
    assert msg.channel == "email"
    assert msg.thread_id == "th-1"
    assert msg.message_id == "em-1"
    assert msg.sender == "alice@example.com"
    assert msg.sender_name == "Alice Smith"
    assert msg.text == "Please review."
    assert "> old line" in msg.raw_text
    assert msg.headers["message-id"] == "<msg-1@example.com>"
    assert msg.headers["in-reply-to"] == "<parent-0@example.com>"
    assert msg.headers["references"] == "<root-0@example.com> <parent-0@example.com>"
    assert msg.headers["x-custom"] == "42"
    assert msg.labels == ("$flagged",)
    assert msg.is_authenticated is True
    assert msg.is_spam is False
    assert len(msg.attachments) == 1
    assert msg.attachments[0] == InboundAttachment(
        attachment_id="blob-1",
        filename="q1.pdf",
        content_type="application/pdf",
        size=2048,
    )

    raw_html_spam = {
        "id": "em-2",
        "threadId": "th-2",
        "from": [{"email": "spammer@bad.example"}],
        "subject": "Win big",
        "sentAt": "2026-04-02T00:00:00Z",
        "keywords": {"$junk": True},
        "mailboxIds": {"mb-inbox": True},
        "htmlBody": [{"partId": "h1", "type": "text/html"}],
        "bodyValues": {"h1": {"value": "<script>x()</script><p>Buy now</p>"}},
    }
    spam = parse_jmap_email(raw_html_spam)
    assert spam.text == "Buy now"
    assert "x()" not in spam.raw_text
    assert spam.is_spam is True

    raw_junk_mailbox = {
        "id": "em-3",
        "threadId": "th-3",
        "from": [{"email": "bulk@bad.example"}],
        "mailboxIds": {"mb-junk": True},
        "keywords": {},
        "preview": "junk preview",
    }
    junk = parse_jmap_email(raw_junk_mailbox, junk_mailbox_ids=frozenset({"mb-junk"}))
    assert junk.is_spam is True
    assert junk.text == "junk preview"


async def test_session_discovery_well_known_explicit_and_auth() -> None:
    seen_urls: list[str] = []
    seen_auths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_urls.append(str(request.url))
        seen_auths.append(request.headers.get("authorization", ""))
        if request.method == "GET":
            return httpx2.Response(200, json=_BASE_SESSION)
        body = json.loads(request.content.decode("utf-8"))
        return httpx2.Response(200, json=_bootstrap_responses(body["methodCalls"]))

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter_basic = JmapAdapter(
        JmapConfig(server_url="https://mail.example.com", username="bot@example.com", password="secret"),
        http_client=client,
    )
    assert isinstance(adapter_basic, ChannelAdapter)

    session = await adapter_basic.discover_session()
    assert seen_urls[0] == "https://mail.example.com/.well-known/jmap"
    expected_basic = "Basic " + base64.b64encode(b"bot@example.com:secret").decode("ascii")
    assert seen_auths[0] == expected_basic
    assert session.account_id == "acc-1"
    assert session.mailboxes_by_role == {
        "inbox": "mb-inbox",
        "sent": "mb-sent",
        "drafts": "mb-drafts",
        "junk": "mb-junk",
    }
    assert session.junk_mailbox_ids == frozenset({"mb-junk"})
    assert session.identity_id == "id-bot"
    assert adapter_basic.self_address == "bot@example.com"

    seen_urls.clear()
    seen_auths.clear()
    adapter_bearer = JmapAdapter(
        JmapConfig(server_url="https://mail.example.com/jmap/session", bearer_token="tok-123"),
        http_client=client,
    )
    session2 = await adapter_bearer.discover_session()
    assert seen_urls[0] == "https://mail.example.com/jmap/session"
    assert seen_auths[0] == "Bearer tok-123"
    assert session2.identity_id == "id-other"

    await adapter_basic.close()
    await adapter_bearer.close()
    await client.aclose()


async def test_catch_up_paginates_dedupes_and_filters_known() -> None:
    query_positions: list[int] = []
    fetched_ids: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(200, json=_BASE_SESSION)
        body = json.loads(request.content.decode("utf-8"))
        calls = body["methodCalls"]
        if calls[0][0] == "Mailbox/get":
            return httpx2.Response(200, json=_bootstrap_responses(calls))
        name, args, call_id = calls[0]
        if name == "Email/query":
            assert args["filter"] == {"inMailbox": "mb-inbox", "notKeyword": "$seen"}
            pos = args["position"]
            query_positions.append(pos)
            if pos == 0:
                return httpx2.Response(
                    200,
                    json={"methodResponses": [["Email/query", {"ids": ["e-1", "e-2"], "total": 3, "queryState": "s1"}, call_id]]},
                )
            return httpx2.Response(
                200,
                json={"methodResponses": [["Email/query", {"ids": ["e-2", "e-3"], "total": 3, "queryState": "s1"}, call_id]]},
            )
        if name == "Email/get":
            fetched_ids.extend(args["ids"])
            emails = [
                {
                    "id": eid,
                    "threadId": f"t-{eid}",
                    "from": [{"email": "alice@example.com"}],
                    "subject": f"Msg {eid}",
                    "receivedAt": "2026-04-01T00:00:00Z",
                    "mailboxIds": {"mb-inbox": True},
                    "keywords": {},
                    "textBody": [{"partId": "p1"}],
                    "bodyValues": {"p1": {"value": f"Body {eid}"}},
                }
                for eid in args["ids"]
            ]
            return httpx2.Response(200, json={"methodResponses": [["Email/get", {"list": emails}, call_id]]})
        return httpx2.Response(404)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = JmapAdapter(
        JmapConfig(
            server_url="https://mail.example.com",
            username="bot@example.com",
            password="pw",
            catchup_page_size=2,
        ),
        http_client=client,
    )
    adapter.set_known_check(lambda mid: mid == "e-2")
    received: list[InboundMessage] = []

    async def on_message(msg: InboundMessage) -> None:
        received.append(msg)

    try:
        count = await adapter.catch_up(on_message)
    finally:
        await adapter.close()
        await client.aclose()

    assert query_positions == [0, 2]
    assert fetched_ids == ["e-1", "e-3"]
    assert count == 2
    assert [m.message_id for m in received] == ["e-1", "e-3"]
    assert adapter._last_email_state == "s1"


async def test_start_sse_state_change_reconnect_and_cancel() -> None:
    sse_hits = 0
    query_hits = 0
    calls_seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal sse_hits, query_hits
        if request.method == "GET" and str(request.url).endswith("/.well-known/jmap"):
            return httpx2.Response(200, json=_BASE_SESSION)
        if request.method == "GET" and "/eventsource/" in str(request.url):
            assert "types=Email" in str(request.url)
            assert "closeafter=no" in str(request.url)
            sse_hits += 1
            if sse_hits == 1:
                stream = _AsyncSSEStream(
                    [
                        b"event: ping\ndata: {\"interval\":30}\n\n",
                        b'event: state\ndata: {"@type":"StateChange","changed":{"acc-1":{"Email":"s2"}}}\n\n',
                    ],
                    fail_with=httpx2.ReadError("stream dropped"),
                )
                return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)
            stream = _AsyncSSEStream(
                [
                    b'event: state\ndata: {"@type":"StateChange","changed":{"acc-1":{"Email":"s2"}}}\n\n',
                    b'event: state\ndata: {"@type":"StateChange","changed":{"acc-1":{"Email":"s3"}}}\n\n',
                ],
                hold_open=True,
            )
            return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

        body = json.loads(request.content.decode("utf-8"))
        calls = body["methodCalls"]
        if calls[0][0] == "Mailbox/get":
            return httpx2.Response(200, json=_bootstrap_responses(calls))
        name, args, call_id = calls[0]
        calls_seen.append(name)
        if name == "Email/query":
            query_hits += 1
            ids = ["e-live-1"] if query_hits == 1 else []
            return httpx2.Response(
                200,
                json={"methodResponses": [["Email/query", {"ids": ids, "total": len(ids), "queryState": "s2"}, call_id]]},
            )
        if name == "Email/changes":
            return httpx2.Response(
                200,
                json={
                    "methodResponses": [
                        ["Email/changes", {"oldState": args["sinceState"], "newState": "s3", "created": ["e-live-2"]}, call_id]
                    ]
                },
            )
        if name == "Email/get":
            emails = [
                {
                    "id": eid,
                    "threadId": f"t-{eid}",
                    "from": [{"email": "alice@example.com"}],
                    "subject": "Live",
                    "receivedAt": "2026-04-01T00:00:00Z",
                    "mailboxIds": {"mb-inbox": True},
                    "keywords": {},
                    "textBody": [{"partId": "p1"}],
                    "bodyValues": {"p1": {"value": f"hello {eid}"}},
                }
                for eid in args["ids"]
            ]
            return httpx2.Response(200, json={"methodResponses": [["Email/get", {"list": emails}, call_id]]})
        return httpx2.Response(404)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = JmapAdapter(
        JmapConfig(
            server_url="https://mail.example.com",
            username="bot@example.com",
            password="pw",
            reconnect_base_s=0.01,
            reconnect_max_s=0.02,
        ),
        http_client=client,
    )
    received: list[str] = []
    got_second = asyncio.Event()

    async def on_message(msg: InboundMessage) -> None:
        received.append(msg.message_id)
        if msg.message_id == "e-live-2":
            got_second.set()

    task = asyncio.create_task(adapter.start(on_message))
    try:
        await asyncio.wait_for(got_second.wait(), timeout=2.0)
    finally:
        await adapter.close()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await client.aclose()

    assert sse_hits >= 2
    assert received == ["e-live-1", "e-live-2"]
    assert "Email/changes" in calls_seen


async def test_send_reply_with_attachments_threading_and_retry(tmp_path: Path) -> None:
    att_file = tmp_path / "report.txt"
    att_file.write_bytes(b"quarterly data")
    missing_file = tmp_path / "missing.txt"
    big_file = tmp_path / "big.bin"
    big_file.write_bytes(b"x" * 100)

    uploaded_bytes: list[bytes] = []
    submitted_payloads: list[dict[str, Any]] = []
    api_attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal api_attempts
        if request.method == "GET":
            return httpx2.Response(200, json=_BASE_SESSION)
        if "/jmap/upload/acc-1/" in str(request.url):
            uploaded_bytes.append(request.content)
            return httpx2.Response(201, json={"blobId": "blob-up-1", "type": "text/plain", "size": len(request.content)})

        body = json.loads(request.content.decode("utf-8"))
        calls = body["methodCalls"]
        if calls[0][0] == "Mailbox/get":
            return httpx2.Response(200, json=_bootstrap_responses(calls))
        if calls[0][0] == "Email/get":
            return httpx2.Response(
                200,
                json={
                    "methodResponses": [
                        [
                            "Email/get",
                            {
                                "list": [
                                    {
                                        "id": "parent-1",
                                        "messageId": ["parent-rfc@example.com"],
                                        "references": ["root-rfc@example.com"],
                                        "subject": "Project Status",
                                        "from": [{"email": "alice@example.com"}],
                                    }
                                ]
                            },
                            calls[0][2],
                        ]
                    ]
                },
            )
        if calls[0][0] == "Email/set":
            api_attempts += 1
            if api_attempts == 1:
                return httpx2.Response(503, json={"error": "temporary"})
            submitted_payloads.append(body)
            return httpx2.Response(
                200,
                json={
                    "methodResponses": [
                        ["Email/set", {"created": {"draft": {"id": "sent-email-99"}}}, "0"],
                        ["EmailSubmission/set", {"created": {"sub": {"id": "sub-99"}}}, "1"],
                    ]
                },
            )
        return httpx2.Response(404)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = JmapAdapter(
        JmapConfig(
            server_url="https://mail.example.com",
            username="bot@example.com",
            password="pw",
            max_attachment_bytes=50,
            send_retry_attempts=3,
            send_retry_base_s=0.0,
        ),
        http_client=client,
    )

    try:
        sent_id = await adapter.send_reply(
            OutboundReply(
                thread_id="th-1",
                in_reply_to="parent-1",
                text="Here is the report.",
                html="<p>Here is the report.</p>",
                attachments=(
                    OutboundAttachment(path=att_file, filename="report.txt", content_type="text/plain"),
                    OutboundAttachment(path=missing_file, filename="missing.txt", content_type="text/plain"),
                    OutboundAttachment(path=big_file, filename="big.bin", content_type="application/octet-stream"),
                ),
            )
        )
    finally:
        await adapter.close()
        await client.aclose()

    assert sent_id == "sent-email-99"
    assert uploaded_bytes == [b"quarterly data"]
    assert api_attempts == 2

    payload = submitted_payloads[0]
    assert set(payload["using"]) == {JMAP_CORE_CAPABILITY, JMAP_MAIL_CAPABILITY, JMAP_SUBMISSION_CAPABILITY}
    email_obj = payload["methodCalls"][0][1]["create"]["draft"]
    assert email_obj["mailboxIds"] == {"mb-drafts": True}
    assert email_obj["keywords"] == {"$draft": True, "$seen": True}
    assert email_obj["from"] == [{"email": "bot@example.com"}]
    assert email_obj["to"] == [{"email": "alice@example.com"}]
    assert email_obj["subject"] == "Re: Project Status"
    assert email_obj["inReplyTo"] == ["parent-rfc@example.com"]
    assert email_obj["references"] == ["root-rfc@example.com", "parent-rfc@example.com"]
    assert email_obj["attachments"] == [
        {"blobId": "blob-up-1", "type": "text/plain", "name": "report.txt", "disposition": "attachment"}
    ]
    assert "Skipped missing attachment 'missing.txt'" in email_obj["bodyValues"]["text"]["value"]
    assert "Skipped attachment 'big.bin'" in email_obj["bodyValues"]["text"]["value"]
    assert "Skipped attachment &#x27;big.bin&#x27;" in email_obj["bodyValues"]["html"]["value"]

    sub_args = payload["methodCalls"][1][1]
    assert sub_args["create"]["sub"] == {"identityId": "id-bot", "emailId": "#draft"}
    assert sub_args["onSuccessUpdateEmail"] == {
        "#sub": {"mailboxIds": {"mb-sent": True}, "keywords/$draft": None, "keywords/$seen": True}
    }


async def test_send_reply_without_attachments_preserves_re_prefix_and_handles_errors() -> None:
    calls_log: list[dict[str, Any]] = []
    fail_submission = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(200, json=_BASE_SESSION)
        body = json.loads(request.content.decode("utf-8"))
        calls = body["methodCalls"]
        if calls[0][0] == "Mailbox/get":
            return httpx2.Response(200, json=_bootstrap_responses(calls))
        if calls[0][0] == "Email/set":
            calls_log.append(body)
            if fail_submission:
                return httpx2.Response(
                    200,
                    json={
                        "methodResponses": [
                            ["Email/set", {"created": {"draft": {"id": "d-1"}}}, "0"],
                            ["EmailSubmission/set", {"notCreated": {"sub": {"type": "forbidden"}}}, "1"],
                        ]
                    },
                )
            return httpx2.Response(
                200,
                json={
                    "methodResponses": [
                        ["Email/set", {"created": {"draft": {"id": "sent-2"}}}, "0"],
                        ["EmailSubmission/set", {"created": {"sub": {"id": "sub-2"}}}, "1"],
                    ]
                },
            )
        return httpx2.Response(404)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = JmapAdapter(
        JmapConfig(server_url="https://mail.example.com", username="bot@example.com", password="pw"),
        http_client=client,
    )
    try:
        sent_id = await adapter.send_reply(
            OutboundReply(
                thread_id="th-2",
                in_reply_to="<rfc-1@example.com>",
                recipient="bob@example.com",
                subject="Re: Already prefixed",
                text="Short reply",
            )
        )
        assert sent_id == "sent-2"
        email_obj = calls_log[0]["methodCalls"][0][1]["create"]["draft"]
        assert email_obj["subject"] == "Re: Already prefixed"
        assert email_obj["inReplyTo"] == ["rfc-1@example.com"]
        assert email_obj["references"] == ["rfc-1@example.com"]
        assert "attachments" not in email_obj
        assert "htmlBody" not in email_obj

        fail_submission = True
        with pytest.raises(RuntimeError, match="EmailSubmission/set failed"):
            await adapter.send_reply(
                OutboundReply(thread_id="th-2", in_reply_to=None, recipient="bob@example.com", text="Fail me")
            )
    finally:
        await adapter.close()
        await client.aclose()


async def test_mark_processed_sets_seen_and_ignores_http_error() -> None:
    seen_updates: list[dict[str, Any]] = []
    should_fail = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(200, json=_BASE_SESSION)
        body = json.loads(request.content.decode("utf-8"))
        calls = body["methodCalls"]
        if calls[0][0] == "Mailbox/get":
            return httpx2.Response(200, json=_bootstrap_responses(calls))
        if should_fail:
            return httpx2.Response(500, json={"error": "boom"})
        seen_updates.append(calls[0][1])
        return httpx2.Response(200, json={"methodResponses": [["Email/set", {"updated": {"em-1": None}}, "seen"]]})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = JmapAdapter(
        JmapConfig(server_url="https://mail.example.com", username="bot@example.com", password="pw", send_retry_attempts=1),
        http_client=client,
    )
    msg = InboundMessage(
        channel="email",
        thread_id="t-1",
        message_id="em-1",
        sender="alice@example.com",
        sender_name=None,
        subject="Hi",
        text="Hi",
        raw_text="Hi",
        timestamp="",
    )
    try:
        await adapter.mark_processed(msg)
        should_fail = True
        await adapter.mark_processed(msg)
    finally:
        await adapter.close()
        await client.aclose()

    assert seen_updates == [{"accountId": "acc-1", "update": {"em-1": {"keywords/$seen": True}}}]


async def test_download_attachment_sanitizes_dedupes_and_enforces_size(tmp_path: Path) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url.endswith("/.well-known/jmap"):
            return httpx2.Response(200, json=_BASE_SESSION)
        if request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            return httpx2.Response(200, json=_bootstrap_responses(body["methodCalls"]))
        if "/blob-ok/" in url:
            return httpx2.Response(200, content=b"safe-data", headers={"content-length": "9"})
        if "/blob-dup/" in url:
            return httpx2.Response(200, content=b"second-data", headers={"content-length": "11"})
        if "/blob-big/" in url:
            return httpx2.Response(200, content=b"0123456789ABCDEF", headers={"content-length": "16"})
        if "/blob-stream-big/" in url:
            return httpx2.Response(200, content=b"0123456789ABCDEF")
        return httpx2.Response(404)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = JmapAdapter(
        JmapConfig(
            server_url="https://mail.example.com",
            username="bot@example.com",
            password="pw",
            max_inbound_attachment_bytes=12,
        ),
        http_client=client,
    )
    msg = InboundMessage(
        channel="email",
        thread_id="t-1",
        message_id="em-1",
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
            InboundAttachment(attachment_id="blob-ok", filename="../../evil.txt", content_type="text/plain"),
            tmp_path,
        )
        p2 = await adapter.download_attachment(
            msg,
            InboundAttachment(attachment_id="blob-dup", filename="dir\\evil.txt", content_type="text/plain"),
            tmp_path,
        )
        p_big = await adapter.download_attachment(
            msg,
            InboundAttachment(attachment_id="blob-big", filename="big.bin", content_type="application/octet-stream"),
            tmp_path,
        )
        p_stream_big = await adapter.download_attachment(
            msg,
            InboundAttachment(attachment_id="blob-stream-big", filename="big2.bin", content_type="application/octet-stream"),
            tmp_path,
        )
    finally:
        await adapter.close()
        await client.aclose()

    assert p1 == tmp_path / "evil.txt"
    assert p1.read_bytes() == b"safe-data"
    assert p2 is not None and p2.parent == tmp_path and p2 != p1
    assert p2.read_bytes() == b"second-data"
    assert p_big is None
    assert p_stream_big is None
    assert "type=text%2Fplain" in requested_urls[2]
