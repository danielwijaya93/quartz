"""Tests for proactive outbound threads, session binding, and `quartz channel send`."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx2
import pytest

from quartz.channels import (
    ChannelAdapter,
    ChannelGateway,
    ChannelStore,
    GatewayConfig,
    InboundGuard,
    InboundMessage,
    MessageHandler,
    OutboundAttachment,
    OutboundMessage,
    OutboundReply,
    OutboundSent,
    send_proactive_email,
)
from quartz.channels.agentmail import MAX_INLINE_ATTACHMENT_BYTES, AgentMailAdapter
from quartz.channels.cli import _handle_channel_cli, build_parser
from quartz.channels.jmap import (
    JMAP_CORE_CAPABILITY,
    JMAP_MAIL_CAPABILITY,
    JMAP_SUBMISSION_CAPABILITY,
    JmapAdapter,
    JmapConfig,
)
from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.kernel.fake import FakeKernel


class _FakeSession:
    def __init__(self, session_id: str) -> None:
        self.id = session_id
        self.name: str | None = None
        self.todos: list[dict[str, str]] = []

    def set_name(self, name: str) -> str:
        self.name = name
        return name

    def save_messages(self, messages: list[dict[str, Any]], *, compacted: bool = False) -> None:
        del messages, compacted

    def save_usage(self, usage: dict[str, Any]) -> None:
        del usage


class _FakeAdapter:
    def __init__(self, self_address: str = "quartz@example.internal") -> None:
        self._self_address = self_address
        self.sent: list[OutboundReply] = []
        self.sent_threads: list[OutboundMessage] = []
        self.processed: list[str] = []
        self.closed = False

    @property
    def name(self) -> str:
        return "email"

    @property
    def self_address(self) -> str:
        return self._self_address

    async def start(self, on_message: MessageHandler) -> None:
        del on_message
        await asyncio.Event().wait()

    async def catch_up(self, on_message: MessageHandler) -> int:
        del on_message
        return 0

    async def send_reply(self, reply: OutboundReply) -> str | None:
        self.sent.append(reply)
        return f"sent-{len(self.sent)}"

    async def send_new_thread(self, message: OutboundMessage) -> OutboundSent:
        self.sent_threads.append(message)
        idx = len(self.sent_threads)
        return OutboundSent(thread_id=f"out-thread-{idx}", message_id=f"out-msg-{idx}")

    async def mark_processed(self, message: InboundMessage) -> None:
        self.processed.append(message.message_id)

    async def download_attachment(self, message: InboundMessage, attachment: Any, dest_dir: Path) -> Path | None:
        del message, attachment, dest_dir
        return None

    async def close(self) -> None:
        self.closed = True


async def _wait_until(predicate: Any, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Timed out waiting for condition")
        await asyncio.sleep(0.01)


FakeAdapter = _FakeAdapter
FakeSession = _FakeSession

_BASE_JMAP_SESSION: dict[str, Any] = {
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
]

_IDENTITIES: list[dict[str, Any]] = [
    {"id": "id-bot", "email": "quartz@example.internal", "name": "Quartz"},
]


def _bootstrap_jmap(method_calls: list[list[Any]]) -> dict[str, Any]:
    responses: list[list[Any]] = []
    for name, _args, call_id in method_calls:
        if name == "Mailbox/get":
            responses.append(["Mailbox/get", {"accountId": "acc-1", "list": _MAILBOXES}, call_id])
        elif name == "Identity/get":
            responses.append(["Identity/get", {"accountId": "acc-1", "list": _IDENTITIES}, call_id])
    return {"methodResponses": responses}


def _make_jmap_adapter(
    handler: Any,
) -> JmapAdapter:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    cfg = JmapConfig(
        server_url="https://mail.example.com",
        username="quartz@example.internal",
        password="secret",
        self_address="quartz@example.internal",
        send_retry_attempts=1,
    )
    return JmapAdapter(cfg, http_client=client)


def test_protocol_conformance_all_adapters() -> None:
    fake = FakeAdapter("quartz@example.internal")
    assert isinstance(fake, ChannelAdapter)

    agentmail = AgentMailAdapter(inbox_id="quartz@agentmail.to", api_key="k")
    assert isinstance(agentmail, ChannelAdapter)

    jmap = JmapAdapter(JmapConfig(server_url="https://mail.example.com", username="quartz@example.internal"))
    assert isinstance(jmap, ChannelAdapter)


async def test_jmap_send_new_thread_with_direct_thread_id_and_attachment(tmp_path: Path) -> None:
    report = tmp_path / "daily-report.txt"
    report.write_text("all metrics green\n", encoding="utf-8")

    captured_calls: list[list[list[Any]]] = []
    uploaded_bytes: list[bytes] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/.well-known/jmap":
            return httpx2.Response(200, json=_BASE_JMAP_SESSION)
        if request.url.path == "/jmap/upload/acc-1/":
            uploaded_bytes.append(request.content)
            return httpx2.Response(201, json={"blobId": "blob-99", "type": "text/plain", "size": len(request.content)})
        if request.url.path == "/jmap/api":
            payload = json.loads(request.content.decode("utf-8"))
            calls = payload["methodCalls"]
            captured_calls.append(calls)
            if calls[0][0] == "Mailbox/get":
                return httpx2.Response(200, json=_bootstrap_jmap(calls))
            if calls[0][0] == "Email/set":
                return httpx2.Response(
                    200,
                    json={
                        "methodResponses": [
                            [
                                "Email/set",
                                {"created": {"draft": {"id": "em-100", "threadId": "thr-100"}}},
                                "0",
                            ],
                            ["EmailSubmission/set", {"created": {"sub": {"id": "sub-100"}}}, "1"],
                        ]
                    },
                )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    adapter = _make_jmap_adapter(handler)
    try:
        sent = await adapter.send_new_thread(
            OutboundMessage(
                recipient="user@example.internal",
                subject="Nightly digest",
                text="Everything passed.",
                html="<p>Everything passed.</p>",
                attachments=(OutboundAttachment(path=report, filename="daily-report.txt", content_type="text/plain"),),
            )
        )
    finally:
        await adapter.close()

    assert sent == OutboundSent(thread_id="thr-100", message_id="em-100")
    assert uploaded_bytes == [b"all metrics green\n"]

    # Bootstrap + atomic Email/set + EmailSubmission/set (no extra Email/get needed)
    assert len(captured_calls) == 2
    email_set_args = captured_calls[1][0][1]
    draft = email_set_args["create"]["draft"]
    assert draft["subject"] == "Nightly digest"
    assert not draft["subject"].startswith("Re:")
    assert "inReplyTo" not in draft
    assert "references" not in draft
    assert draft["to"] == [{"email": "user@example.internal"}]
    assert draft["from"] == [{"email": "quartz@example.internal"}]
    assert draft["htmlBody"] == [{"partId": "html", "type": "text/html"}]
    assert draft["bodyValues"]["html"]["value"] == "<p>Everything passed.</p>"
    assert draft["attachments"] == [
        {"blobId": "blob-99", "type": "text/plain", "name": "daily-report.txt", "disposition": "attachment"}
    ]


async def test_jmap_send_new_thread_fetches_thread_id_when_omitted() -> None:
    seen_methods: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/.well-known/jmap":
            return httpx2.Response(200, json=_BASE_JMAP_SESSION)
        if request.url.path == "/jmap/api":
            payload = json.loads(request.content.decode("utf-8"))
            calls = payload["methodCalls"]
            seen_methods.extend(c[0] for c in calls)
            if calls[0][0] == "Mailbox/get":
                return httpx2.Response(200, json=_bootstrap_jmap(calls))
            if calls[0][0] == "Email/set":
                return httpx2.Response(
                    200,
                    json={
                        "methodResponses": [
                            ["Email/set", {"created": {"draft": {"id": "em-200"}}}, "0"],
                            ["EmailSubmission/set", {"created": {"sub": {"id": "sub-200"}}}, "1"],
                        ]
                    },
                )
            if calls[0][0] == "Email/get":
                assert calls[0][1]["ids"] == ["em-200"]
                assert calls[0][1]["properties"] == ["threadId"]
                return httpx2.Response(
                    200,
                    json={
                        "methodResponses": [
                            ["Email/get", {"list": [{"id": "em-200", "threadId": "thr-fetched-200"}]}, "tid"],
                        ]
                    },
                )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    adapter = _make_jmap_adapter(handler)
    try:
        sent = await adapter.send_new_thread(
            OutboundMessage(recipient="user@example.internal", subject="Backup OK", text="Done.")
        )
    finally:
        await adapter.close()

    assert sent == OutboundSent(thread_id="thr-fetched-200", message_id="em-200")
    assert "Email/get" in seen_methods


async def test_jmap_send_new_thread_falls_back_to_message_id_if_thread_lookup_fails() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/.well-known/jmap":
            return httpx2.Response(200, json=_BASE_JMAP_SESSION)
        if request.url.path == "/jmap/api":
            payload = json.loads(request.content.decode("utf-8"))
            calls = payload["methodCalls"]
            if calls[0][0] == "Mailbox/get":
                return httpx2.Response(200, json=_bootstrap_jmap(calls))
            if calls[0][0] == "Email/set":
                return httpx2.Response(
                    200,
                    json={
                        "methodResponses": [
                            ["Email/set", {"created": {"draft": {"id": "em-300"}}}, "0"],
                            ["EmailSubmission/set", {"created": {"sub": {"id": "sub-300"}}}, "1"],
                        ]
                    },
                )
            if calls[0][0] == "Email/get":
                return httpx2.Response(500, json={"error": "boom"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    adapter = _make_jmap_adapter(handler)
    try:
        sent = await adapter.send_new_thread(
            OutboundMessage(recipient="user@example.internal", subject="Cron alert", text="Check logs.")
        )
    finally:
        await adapter.close()

    assert sent == OutboundSent(thread_id="em-300", message_id="em-300")


async def test_agentmail_send_new_thread_payload_attachments_and_oversized(tmp_path: Path) -> None:
    small_file = tmp_path / "summary.txt"
    small_file.write_text("ok", encoding="utf-8")
    big_file = tmp_path / "huge.bin"
    with big_file.open("wb") as fh:
        fh.truncate(MAX_INLINE_ATTACHMENT_BYTES + 1)

    recorded: list[tuple[bytes, dict[str, Any]]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        recorded.append((request.url.raw_path, json.loads(request.content.decode("utf-8"))))
        if len(recorded) == 1:
            return httpx2.Response(200, json={"thread_id": "am-thr-1", "message_id": "am-msg-1"})
        return httpx2.Response(200, json={"threadId": "am-thr-2", "messageId": "am-msg-2"})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = AgentMailAdapter(
        inbox_id="quartz@agentmail.to",
        api_key="test-key",
        http_client=client,
        send_retry_attempts=1,
    )
    try:
        sent1 = await adapter.send_new_thread(
            OutboundMessage(
                recipient="user@example.com",
                subject="Morning briefing",
                text="All systems nominal.",
                html="<p>All systems nominal.</p>",
                attachments=(
                    OutboundAttachment(path=small_file, filename="summary.txt", content_type="text/plain"),
                    OutboundAttachment(path=big_file, filename="huge.bin", content_type="application/octet-stream"),
                ),
            )
        )
        sent2 = await adapter.send_new_thread(
            OutboundMessage(recipient="user@example.com", subject="Follow-up", text="Ping")
        )
    finally:
        await adapter.close()

    assert sent1 == OutboundSent(thread_id="am-thr-1", message_id="am-msg-1")
    assert sent2 == OutboundSent(thread_id="am-thr-2", message_id="am-msg-2")

    path1, body1 = recorded[0]
    assert path1 == b"/v0/inboxes/quartz%40agentmail.to/messages/send"
    assert body1["to"] == ["user@example.com"]
    assert body1["subject"] == "Morning briefing"
    assert "All systems nominal." in body1["text"]
    assert "exceeds 5 MB inline limit" in body1["text"]
    assert "exceeds 5 MB inline limit" in body1["html"]
    assert body1["attachments"] == [
        {
            "filename": "summary.txt",
            "content": base64.b64encode(b"ok").decode("ascii"),
            "content_type": "text/plain",
        }
    ]


def test_store_bind_outbound_thread_and_rate_limit(tmp_path: Path) -> None:
    store = ChannelStore(tmp_path / "state.db")
    try:
        rec = store.bind_outbound_thread(
            "email",
            "thr-proactive-1",
            "sess_cron_99",
            "Disk alert",
            recipient="user@example.internal",
            message_id="msg-proactive-1",
        )
        assert rec.channel == "email"
        assert rec.thread_id == "thr-proactive-1"
        assert rec.session_id == "sess_cron_99"
        assert rec.subject == "Disk alert"
        assert rec.last_message_id == "msg-proactive-1"
        assert rec.last_sender == "user@example.internal"
        assert rec.status == "idle"

        fetched = store.get_thread("email", "thr-proactive-1")
        assert fetched == rec
        assert store.get_thread_by_session_id("sess_cron_99") == rec
        assert store.count_recent_outbound("email", "thr-proactive-1") == 1
    finally:
        store.close()


async def test_send_proactive_email_helper_binding_and_validation(tmp_path: Path) -> None:
    report = tmp_path / "report.csv"
    report.write_text("k,v\na,1\n", encoding="utf-8")
    adapter = FakeAdapter("quartz@example.internal")
    store = ChannelStore(tmp_path / "state.db")
    try:
        with pytest.raises(FileNotFoundError):
            await send_proactive_email(
                adapter=adapter,
                store=store,
                recipient="user@example.internal",
                subject="Missing att",
                text="Hi",
                attachments=[tmp_path / "does-not-exist.txt"],
            )
        assert adapter.sent_threads == []

        sent_bound = await send_proactive_email(
            adapter=adapter,
            store=store,
            recipient="user@example.internal",
            subject="Daily **check**",
            text="All **green**.",
            attachments=[report],
            session_id="sess_bound_1",
        )
        assert sent_bound == OutboundSent(thread_id="out-thread-1", message_id="out-msg-1")
        outbound = adapter.sent_threads[0]
        assert outbound.html is not None and "<strong>green</strong>" in outbound.html
        assert len(outbound.attachments) == 1
        assert outbound.attachments[0].filename == "report.csv"
        assert outbound.attachments[0].content_type == "text/csv"
        rec = store.get_thread("email", "out-thread-1")
        assert rec is not None and rec.session_id == "sess_bound_1"
        assert store.count_recent_outbound("email", "out-thread-1") == 1

        sent_unbound = await send_proactive_email(
            adapter=adapter,
            store=store,
            recipient="user@example.internal",
            subject="One-way alert",
            text="Plain only",
            render_html=False,
        )
        assert adapter.sent_threads[1].html is None
        assert store.get_thread("email", sent_unbound.thread_id) is None
        assert store.count_recent_outbound("email", sent_unbound.thread_id) == 1
    finally:
        store.close()


async def test_proactive_thread_resumes_exact_session_on_reply(tmp_path: Path) -> None:
    adapter = FakeAdapter("quartz@example.internal")
    store = ChannelStore(tmp_path / "state.db")
    guard = InboundGuard(self_address="quartz@example.internal", allowlist=["user@example.internal"])
    seen_resumes: list[str | None] = []

    def factory(*, resume_id: str | None = None) -> AgentRuntime:
        seen_resumes.append(resume_id)
        session = FakeSession(resume_id or "unexpected-new-session")
        kernel = FakeKernel(cwd=tmp_path)
        return AgentRuntime(
            cwd=tmp_path,
            kernel=kernel,
            client=None,  # type: ignore[arg-type]
            provider_name="fake",
            model="fake-model",
            effort="low",
            system_prompt="sys",
            active_session=session,  # type: ignore[arg-type]
            messages=[],
            usage_stats=TurnUsage(),
            max_context_tokens=8000,
            compact_reserve_tokens=1000,
            keep_recent_tokens=2000,
        )

    async def loop_fn(client: Any, model: str, sys_prompt: str, messages: list[dict[str, Any]], kernel: Any, **kw: Any):
        del client, model, sys_prompt, kernel, kw
        return "Resumed cron session cleanly!", messages, 7

    sent = await send_proactive_email(
        adapter=adapter,
        store=store,
        recipient="user@example.internal",
        subject="Nightly build status",
        text="Build #42 finished with warnings.",
        session_id="sess_cron_42",
    )

    gw = ChannelGateway(
        adapter=adapter,
        store=store,
        guard=guard,
        config=GatewayConfig(cwd=tmp_path, idle_timeout_s=5.0),
        runtime_factory=factory,
        loop_fn=loop_fn,
    )
    try:
        reply_msg = InboundMessage(
            channel="email",
            thread_id=sent.thread_id,
            message_id="reply-1",
            sender="user@example.internal",
            sender_name="User",
            subject="Re: Nightly build status",
            text="What were the warnings?",
            raw_text="What were the warnings?",
            timestamp="2026-12-23T12:00:00Z",
            is_authenticated=True,
        )
        await gw.handle_message(reply_msg)
        await _wait_until(lambda: len(adapter.sent) == 1)

        assert seen_resumes == ["sess_cron_42"]
        outbound_reply = adapter.sent[0]
        assert outbound_reply.thread_id == sent.thread_id
        assert outbound_reply.in_reply_to == "reply-1"
        assert outbound_reply.recipient == "user@example.internal"
        assert outbound_reply.text == "Resumed cron session cleanly!"
        # 1 proactive outbound + 1 reply = 2 total in outbox window
        assert store.count_recent_outbound("email", sent.thread_id) == 2
    finally:
        await gw.shutdown()


def test_cli_send_parses_flags_and_executes_with_session_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "state.db"
    att = tmp_path / "note.txt"
    att.write_text("attached content", encoding="utf-8")

    parser = build_parser()
    args = parser.parse_args(
        [
            "send",
            "--transport",
            "jmap",
            "--inbox",
            "quartz@example.internal",
            "--jmap-url",
            "http://127.0.0.1:8080",
            "--to",
            "user@example.internal",
            "--subject",
            "Job complete",
            "--body",
            "All done",
            "--attach",
            str(att),
            "--session-id",
            "sess_cli_1",
            "--state-db",
            str(db_path),
        ]
    )
    assert args.subcommand == "send"
    assert args.to == "user@example.internal"
    assert args.subject == "Job complete"
    assert args.body == "All done"
    assert args.attach == [att]
    assert args.session_id == "sess_cli_1"

    fake = FakeAdapter("quartz@example.internal")
    with patch("quartz.channels.cli.build_channel_adapter", return_value=fake):
        _handle_channel_cli(
            [
                "send",
                "--transport",
                "jmap",
                "--inbox",
                "quartz@example.internal",
                "--jmap-url",
                "http://127.0.0.1:8080",
                "--to",
                "user@example.internal",
                "--subject",
                "Job complete",
                "--body",
                "All **done**",
                "--attach",
                str(att),
                "--session-id",
                "sess_cli_1",
                "--state-db",
                str(db_path),
            ]
        )

    out = capsys.readouterr().out
    assert "Sent thread=out-thread-1 message=out-msg-1 to=user@example.internal session=sess_cli_1" in out
    assert fake.closed is True
    assert len(fake.sent_threads) == 1
    assert fake.sent_threads[0].attachments[0].filename == "note.txt"

    store = ChannelStore(db_path)
    try:
        rec = store.get_thread("email", "out-thread-1")
        assert rec is not None and rec.session_id == "sess_cli_1"
    finally:
        store.close()

    # Env fallback for --to (QUARTZ_CHANNEL_ALLOW), stdin body, and --bind-current-session
    monkeypatch.setenv("QUARTZ_CHANNEL_INBOX", "quartz@example.internal")
    monkeypatch.setenv("QUARTZ_CHANNEL_ALLOW", "user@example.internal,other@example.internal")
    monkeypatch.setenv("QUARTZ_SESSION_ID", "sess_from_env")
    monkeypatch.delenv("QUARTZ_CHANNEL_TO", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO("Body from stdin\n"))

    fake2 = FakeAdapter("quartz@example.internal")
    with patch("quartz.channels.cli.build_channel_adapter", return_value=fake2):
        _handle_channel_cli(
            [
                "send",
                "--subject",
                "Stdin alert",
                "--bind-current-session",
                "--state-db",
                str(db_path),
            ]
        )
    out2 = capsys.readouterr().out
    assert "to=user@example.internal session=sess_from_env" in out2
    assert fake2.sent_threads[0].text == "Body from stdin\n"
    assert fake2.closed is True


def test_cli_send_errors_when_bind_current_session_missing_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("QUARTZ_SESSION_ID", raising=False)
    monkeypatch.setenv("QUARTZ_CHANNEL_INBOX", "quartz@example.internal")
    monkeypatch.setenv("QUARTZ_CHANNEL_TO", "user@example.internal")
    with pytest.raises(SystemExit):
        _handle_channel_cli(
            [
                "send",
                "--subject",
                "Oops",
                "--body",
                "hello",
                "--bind-current-session",
                "--state-db",
                str(tmp_path / "state.db"),
            ]
        )


async def test_kernel_and_bash_export_quartz_session_id_for_bind_current_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from quartz.kernel.client import KernelClient

    monkeypatch.delenv("QUARTZ_SESSION_ID", raising=False)
    kc = KernelClient(cwd=tmp_path, prewarm=False, adopt_detached=False)
    kc.start()
    try:
        kc.configure(env_session_id="sess_env_export_42")
        # Worker env and bash env both contain QUARTZ_SESSION_ID.
        worker_env = kc._build_env(for_worker=True)
        bash_env = kc._build_env(for_worker=False)
        assert worker_env["QUARTZ_SESSION_ID"] == "sess_env_export_42"
        assert bash_env["QUARTZ_SESSION_ID"] == "sess_env_export_42"
        # Non-channel mode keeps HostBashManager.session_id unscoped for detached job visibility.
        assert kc._bash_manager.session_id is None

        # Verify actual Python cell subprocess sees QUARTZ_SESSION_ID.
        cell = await kc.exec_cell("import os; print(os.environ.get('QUARTZ_SESSION_ID', ''))")
        assert cell.ok is True
        assert cell.stdout.strip() == "sess_env_export_42"

        # Verify HostBashManager subprocess also receives QUARTZ_SESSION_ID directly.
        started = kc._bash_manager.start_bash('printf "%s" "$QUARTZ_SESSION_ID"')
        res = await kc._bash_manager.wait_job(int(started["pid"]))
        assert res["exit_code"] == 0
        assert res["output"].strip() == "sess_env_export_42"

        # Channel mode updates both QUARTZ_SESSION_ID and HostBashManager.session_id.
        kc.configure(session_id="sess_channel_99")
        assert kc._bash_manager.session_id == "sess_channel_99"
        assert kc._build_env(for_worker=True)["QUARTZ_SESSION_ID"] == "sess_channel_99"
        started2 = kc._bash_manager.start_bash('printf "%s" "$QUARTZ_SESSION_ID"')
        res2 = await kc._bash_manager.wait_job(int(started2["pid"]))
        assert res2["exit_code"] == 0
        assert res2["output"].strip() == "sess_channel_99"
    finally:
        kc.close()


def test_cli_send_with_attach_and_no_body_does_not_block_on_tty_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    att = tmp_path / "report.csv"
    att.write_text("a,b\n1,2\n", encoding="utf-8")
    db_path = tmp_path / "state.db"

    class _ExplodingTtyStdin:
        def isatty(self) -> bool:
            return True

        def read(self) -> str:
            raise AssertionError("stdin.read() must not be called on a TTY when --attach is supplied")

    monkeypatch.setattr("sys.stdin", _ExplodingTtyStdin())
    monkeypatch.setenv("QUARTZ_CHANNEL_INBOX", "quartz@example.internal")
    monkeypatch.setenv("QUARTZ_CHANNEL_TO", "user@example.internal")

    fake = FakeAdapter("quartz@example.internal")
    with patch("quartz.channels.cli.build_channel_adapter", return_value=fake):
        _handle_channel_cli(
            [
                "send",
                "--subject",
                "Attachment only",
                "--attach",
                str(att),
                "--state-db",
                str(db_path),
            ]
        )
    out = capsys.readouterr().out
    assert "Sent thread=out-thread-1" in out
    assert fake.sent_threads[0].text == ""
    assert len(fake.sent_threads[0].attachments) == 1

    # Neither --body nor --attach on a TTY fails immediately without calling stdin.read().
    with pytest.raises(SystemExit):
        _handle_channel_cli(
            [
                "send",
                "--subject",
                "Empty TTY",
                "--state-db",
                str(db_path),
            ]
        )


def test_concurrent_channel_send_process_writes_to_wal_state_db_while_gateway_active(tmp_path: Path) -> None:
    import subprocess
    import sys

    db_path = tmp_path / "state.db"
    gw_store = ChannelStore(db_path)
    try:
        journal_mode = gw_store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(journal_mode).lower() == "wal"
        gw_store.upsert_thread("email", "t-existing", "sess-existing", "Existing", status="idle")

        # Hold a brief write transaction from the gateway connection while a child process opens & writes.
        gw_store._conn.execute("BEGIN IMMEDIATE")
        script = (
            "from pathlib import Path; "
            "from quartz.channels.store import ChannelStore; "
            f"s = ChannelStore(Path({str(db_path)!r})); "
            "s.bind_outbound_thread('email', 't-sub', 'sess-sub', 'Sub', recipient='owner@example.com', message_id='m-sub'); "
            "s.close()"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        # Release the gateway write lock shortly so busy_timeout lets the child succeed cleanly.
        import time as _t

        _t.sleep(0.15)
        gw_store._conn.commit()
        stdout, stderr = proc.communicate(timeout=10)
        assert proc.returncode == 0, f"Child failed: stdout={stdout!r} stderr={stderr!r}"

        rec = gw_store.get_thread("email", "t-sub")
        assert rec is not None and rec.session_id == "sess-sub"
        assert gw_store.count_recent_outbound("email", "t-sub") == 1
    finally:
        gw_store.close()
