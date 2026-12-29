"""Layer 2: Cross-language wire & storage differential/interop tests.

Tests real interop between Python Quartz modules and the compiled Go binary
``dist/quartz-go`` over SQLite, Unix domain sockets, and JSONL session logs.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from quartz.channels.mailbox_proxy import ProxyMailboxAdapter
from quartz.channels.store import ChannelStore
from quartz.core.session import Session
from quartz.sudo.protocol import ipc_call

REPO_ROOT = Path(__file__).resolve().parents[2]
QUARTZ_GO = REPO_ROOT / "dist" / "quartz-go"


def _require_go_binary() -> Path:
    if not QUARTZ_GO.is_file():
        pytest.fail(f"Go binary not found at {QUARTZ_GO}; run `make build` first.")
    return QUARTZ_GO


def _wait_for_socket(sock_path: Path, proc: subprocess.Popen[bytes], timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if sock_path.exists():
            return
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            raise RuntimeError(
                f"Process exited early (code={proc.returncode}) before creating {sock_path}\n"
                f"stdout: {out.decode(errors='replace')}\nstderr: {err.decode(errors='replace')}"
            )
        time.sleep(0.02)
    raise TimeoutError(f"Timed out waiting for Unix socket {sock_path}")


def _terminate(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3)


def _write_mock_auth_env(home_dir: Path, base_url: str, *, model: str = "mock-model") -> dict[str, str]:
    quartz_dir = home_dir / ".quartz"
    quartz_dir.mkdir(parents=True, exist_ok=True)
    sessions_dir = quartz_dir / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    auth_file = quartz_dir / "auth.json"
    auth_file.write_text(
        json.dumps({"openai": {"api_key": "sk-parity-test", "base_url": base_url}}),
        encoding="utf-8",
    )
    os.chmod(auth_file, 0o600)
    settings_file = quartz_dir / "settings.json"
    settings_file.write_text(
        json.dumps({"provider": "openai", "model": model, "effort": "low"}),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["HOME"] = str(home_dir)
    env["SESSION_DIR"] = str(sessions_dir)
    env["QUARTZ_AUTH_FILE"] = str(auth_file)
    return env


class _MockJMAPServer:
    """Minimal JMAP server implementing discovery + read/write methods."""

    def __init__(self, inbox_address: str = "bot@example.test") -> None:
        self.inbox_address = inbox_address
        self.account_id = "acct-1"
        self.inbox_id = "mb-inbox"
        self.sent_id = "mb-sent"
        self.junk_id = "mb-junk"
        self.identity_id = "id-1"
        self.emails: list[dict[str, Any]] = [
            {
                "id": "msg-101",
                "threadId": "thr-101",
                "mailboxIds": {self.inbox_id: True},
                "from": [{"name": "Alice", "email": "alice@example.test"}],
                "to": [{"email": inbox_address}],
                "subject": "Parity ping",
                "receivedAt": "2026-12-29T10:00:00Z",
                "keywords": {},
                "headers": [
                    {"name": "Authentication-Results", "value": "mail.example.test; spf=pass dkim=pass"},
                ],
                "textBody": [{"partId": "p1", "type": "text/plain"}],
                "htmlBody": [],
                "attachments": [],
                "bodyValues": {"p1": {"value": "Hello from mock JMAP"}},
            }
        ]
        self.created_emails: list[dict[str, Any]] = []
        self.submissions: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path == "/.well-known/jmap":
                    base = f"http://127.0.0.1:{outer.port}"
                    self._send_json(
                        200,
                        {
                            "capabilities": {
                                "urn:ietf:params:jmap:core": {},
                                "urn:ietf:params:jmap:mail": {},
                                "urn:ietf:params:jmap:submission": {},
                            },
                            "accounts": {
                                outer.account_id: {
                                    "name": outer.inbox_address,
                                    "isPersonal": True,
                                    "isReadOnly": False,
                                    "accountCapabilities": {
                                        "urn:ietf:params:jmap:mail": {},
                                        "urn:ietf:params:jmap:submission": {},
                                    },
                                }
                            },
                            "primaryAccounts": {
                                "urn:ietf:params:jmap:mail": outer.account_id,
                                "urn:ietf:params:jmap:submission": outer.account_id,
                            },
                            "username": outer.inbox_address,
                            "apiUrl": f"{base}/jmap/api",
                            "uploadUrl": f"{base}/jmap/upload/{{accountId}}/",
                            "downloadUrl": f"{base}/jmap/download/{{accountId}}/{{blobId}}/{{name}}",
                            "eventSourceUrl": f"{base}/jmap/events",
                            "state": "1",
                        },
                    )
                    return
                self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:
                if self.path != "/jmap/api":
                    self._send_json(404, {"error": "not found"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                responses: list[list[Any]] = []
                for call in body.get("methodCalls", []):
                    name, args, call_id = call[0], call[1] if len(call) > 1 else {}, call[2]
                    if name == "Mailbox/get":
                        responses.append(
                            [
                                "Mailbox/get",
                                {
                                    "accountId": outer.account_id,
                                    "state": "1",
                                    "list": [
                                        {"id": outer.inbox_id, "name": "Inbox", "role": "inbox"},
                                        {"id": outer.sent_id, "name": "Sent", "role": "sent"},
                                        {"id": outer.junk_id, "name": "Junk", "role": "junk"},
                                    ],
                                    "notFound": [],
                                },
                                call_id,
                            ]
                        )
                    elif name == "Identity/get":
                        responses.append(
                            [
                                "Identity/get",
                                {
                                    "accountId": outer.account_id,
                                    "state": "1",
                                    "list": [
                                        {
                                            "id": outer.identity_id,
                                            "name": "Quartz Bot",
                                            "email": outer.inbox_address,
                                        }
                                    ],
                                    "notFound": [],
                                },
                                call_id,
                            ]
                        )
                    elif name == "Email/query":
                        ids = [e["id"] for e in outer.emails]
                        responses.append(
                            [
                                "Email/query",
                                {
                                    "accountId": outer.account_id,
                                    "queryState": "1",
                                    "canCalculateChanges": False,
                                    "position": 0,
                                    "ids": ids,
                                    "total": len(ids),
                                },
                                call_id,
                            ]
                        )
                    elif name == "Email/get":
                        want = set(args.get("ids") or [])
                        found = [e for e in outer.emails if not want or e["id"] in want]
                        responses.append(
                            [
                                "Email/get",
                                {
                                    "accountId": outer.account_id,
                                    "state": "1",
                                    "list": found,
                                    "notFound": [],
                                },
                                call_id,
                            ]
                        )
                    elif name == "Email/set":
                        created = {}
                        for cid, obj in (args.get("create") or {}).items():
                            eid = f"created-{len(outer.created_emails) + 1}"
                            outer.created_emails.append(obj)
                            created[cid] = {"id": eid, "threadId": obj.get("threadId", f"thr-{eid}")}
                        updated = {eid: None for eid in (args.get("update") or {})}
                        responses.append(
                            [
                                "Email/set",
                                {
                                    "accountId": outer.account_id,
                                    "oldState": "1",
                                    "newState": "2",
                                    "created": created,
                                    "updated": updated,
                                    "notCreated": {},
                                    "notUpdated": {},
                                },
                                call_id,
                            ]
                        )
                    elif name == "EmailSubmission/set":
                        created = {}
                        for cid, obj in (args.get("create") or {}).items():
                            sid = f"sub-{len(outer.submissions) + 1}"
                            outer.submissions.append(obj)
                            created[cid] = {"id": sid}
                        responses.append(
                            [
                                "EmailSubmission/set",
                                {
                                    "accountId": outer.account_id,
                                    "oldState": "1",
                                    "newState": "2",
                                    "created": created,
                                    "notCreated": {},
                                },
                                call_id,
                            ]
                        )
                    else:
                        responses.append(["error", {"type": "unknownMethod", "description": name}, call_id])

                self._send_json(
                    200,
                    {
                        "sessionState": "1",
                        "methodResponses": responses,
                    },
                )

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)


class _MockOpenAISSE:
    """Minimal OpenAI-compatible SSE server returning a fixed assistant message."""

    def __init__(self, reply_text: str) -> None:
        self.reply_text = reply_text
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:
                if not self.path.endswith("/chat/completions"):
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                outer.requests.append(body)

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                chunk = {
                    "id": "chatcmpl-parity-1",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": body.get("model", "mock-model"),
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": outer.reply_text},
                            "finish_reason": None,
                        }
                    ],
                }
                end_chunk = {
                    "id": "chatcmpl-parity-1",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": body.get("model", "mock-model"),
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(f"data: {json.dumps(end_chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)


def test_sqlite_state_db_interop(tmp_path: Path) -> None:
    """Python ChannelStore writes -> Go `channel status --state-db` reads accurately."""
    go_bin = _require_go_binary()
    db_path = tmp_path / "state.db"

    store = ChannelStore(db_path)
    try:
        store.mark_channel_initialized("email")
        store.upsert_thread(
            "email",
            "thr-alpha-001",
            "sess-alpha-001",
            "Quarterly Parity Audit",
            last_message_id="msg-a1",
            last_sender="alice@example.test",
            status="idle",
        )
        store.upsert_thread(
            "email",
            "thr-beta-002",
            "sess-beta-002",
            "Release Checklist",
            last_message_id="msg-b1",
            last_sender="bob@example.test",
            status="working",
        )
        store.claim_inbound("email", "msg-a1", "thr-alpha-001", "alice@example.test", status="done")
        store.claim_inbound("email", "msg-b1", "thr-beta-002", "bob@example.test", status="queued")
        store.record_outbound("email", "thr-alpha-001", "msg-a1", "out-a1")
        store.record_outbound("email", "thr-beta-002", "msg-b1", "out-b1")
    finally:
        store.close()

    res = subprocess.run(
        [str(go_bin), "channel", "status", "--state-db", str(db_path)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 0, f"stderr: {res.stderr}\nstdout: {res.stdout}"
    out = res.stdout
    for expected in (
        "thr-alpha-001",
        "sess-alpha-001",
        "alice@example.test",
        "Quarterly Parity Audit",
        "thr-beta-002",
        "sess-beta-002",
        "bob@example.test",
        "Release Checklist",
    ):
        assert expected in out, f"Missing {expected!r} in `channel status` output:\n{out}"


def test_unix_socket_mailbox_proxy_interop(tmp_path: Path) -> None:
    """Python ProxyMailboxAdapter client <-> Go `channel mailbox-proxy` server."""
    go_bin = _require_go_binary()
    jmap = _MockJMAPServer(inbox_address="bot@example.test")
    jmap.start()

    pw_file = tmp_path / "jmap.password"
    pw_file.write_text("mock-password\n", encoding="utf-8")
    os.chmod(pw_file, 0o600)
    sock_path = tmp_path / "mailbox.sock"

    proc = subprocess.Popen(
        [
            str(go_bin),
            "channel",
            "mailbox-proxy",
            "--socket",
            str(sock_path),
            "--inbox",
            "bot@example.test",
            "--jmap-url",
            jmap.base_url,
            "--password-file",
            str(pw_file),
            "--allowed-uid",
            str(os.getuid()),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for_socket(sock_path, proc, timeout_s=5.0)

        async def _exercise() -> tuple[Any, int, list[Any]]:
            adapter = ProxyMailboxAdapter(sock_path, request_timeout=10.0)
            try:
                session = await adapter.discover_session()
                received: list[Any] = []

                async def on_msg(msg: Any) -> None:
                    received.append(msg)

                count = await adapter.catch_up(on_msg)
                return session, count, received
            finally:
                await adapter.close()

        session, count, received = asyncio.run(_exercise())
        assert session.account_id == jmap.account_id
        assert session.identity_email == "bot@example.test"
        assert session.mailboxes_by_role.get("inbox") == jmap.inbox_id
        assert count >= 1
        assert len(received) >= 1
        assert received[0].subject == "Parity ping"
        assert received[0].sender == "alice@example.test"
    finally:
        _terminate(proc)
        jmap.stop()


def test_unix_socket_sudo_broker_interop(tmp_path: Path) -> None:
    """Python `quartz.sudo.protocol.ipc_call` <-> Go `sudo broker` server."""
    go_bin = _require_go_binary()
    req_sock = tmp_path / "req.sock"
    ctrl_sock = tmp_path / "ctrl.sock"
    web_sock = tmp_path / "web.sock"
    creds_file = tmp_path / "credentials.json"
    audit_log = tmp_path / "audit.jsonl"
    config_file = tmp_path / "config.json"

    creds_file.write_text("[]", encoding="utf-8")
    os.chmod(creds_file, 0o600)
    config_file.write_text(
        json.dumps(
            {
                "rp_id": "localhost",
                "port": 9443,
                "allowed_uids": [os.getuid()],
                "req_sock": str(req_sock),
                "ctrl_sock": str(ctrl_sock),
                "web_sock": str(web_sock),
                "credentials_file": str(creds_file),
                "audit_log": str(audit_log),
            }
        ),
        encoding="utf-8",
    )

    proc = subprocess.Popen(
        [str(go_bin), "sudo", "broker", "--config", str(config_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for_socket(req_sock, proc, timeout_s=5.0)
        resp = ipc_call(req_sock, {"action": "status", "request_id": "missing"}, timeout=5.0)
        assert isinstance(resp, dict)
        assert resp.get("ok") is False
        assert resp.get("error") or resp.get("message")
    finally:
        _terminate(proc)


def test_session_jsonl_interop(tmp_path: Path) -> None:
    """Go `-p "hello" --json` writes JSONL -> Python `Session.load(...)` reads it cleanly."""
    go_bin = _require_go_binary()
    llm = _MockOpenAISSE("hello from go mock llm")
    llm.start()
    try:
        home_dir = tmp_path / "home"
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True)
        env = _write_mock_auth_env(home_dir, llm.base_url)

        res = subprocess.run(
            [
                str(go_bin),
                "-p",
                "hello",
                "--json",
                "--provider",
                "openai",
                "--model",
                "mock-model",
                "--cwd",
                str(work_dir),
            ],
            env=env,
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res.returncode == 0, f"stderr: {res.stderr}\nstdout: {res.stdout}"
        payload = json.loads(res.stdout)
        session_id = payload["session_id"]
        assert session_id

        sessions_dir = Path(env["SESSION_DIR"])
        session, messages = Session.load(session_id, sessions_dir=sessions_dir)
        assert session.id == session_id
        roles = [m.get("role") for m in messages]
        assert "user" in roles, f"Missing user message in {messages!r}"
        assert "assistant" in roles, f"Missing assistant message in {messages!r}"
        user_text = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
        asst_text = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "assistant")
        assert "hello" in user_text
        assert "hello from go mock llm" in asst_text
    finally:
        llm.stop()
