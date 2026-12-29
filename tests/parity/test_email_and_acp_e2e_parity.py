"""Layer 4A: Deterministic Email (quartz@q.systems) & ACP-Direct (agy@q.systems) E2E Parity Tests.

Spawns the real compiled ``dist/quartz-go channel email`` binary against:
1. A local mock JMAP server (discovery, Mailbox/get, Identity/get, Email/query,
   Email/get, Email/set, EmailSubmission/set, upload, download, and SSE events).
2. A local mock OpenAI-compatible SSE server (for quartz email turns).
3. A local fake ACP subprocess speaking stdio NDJSON JSON-RPC (for --acp-direct turns).
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
QUARTZ_GO = REPO_ROOT / "dist" / "quartz-go"

# Valid 1x1 red PNG (68 bytes).
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _require_go_binary() -> Path:
    if not QUARTZ_GO.is_file():
        pytest.fail(f"Go binary not found at {QUARTZ_GO}; run `make build` first.")
    return QUARTZ_GO


def _terminate(proc: subprocess.Popen[bytes]) -> tuple[str, str]:
    if proc.poll() is None:
        proc.terminate()
        try:
            out, err = proc.communicate(timeout=4)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate(timeout=2)
    else:
        out, err = proc.communicate(timeout=2)
    return out.decode(errors="replace"), err.decode(errors="replace")


def _wait_until(
    predicate: Callable[[], bool],
    timeout_s: float = 10.0,
    interval_s: float = 0.03,
    proc: subprocess.Popen[bytes] | None = None,
    desc: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        if proc is not None and proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            raise AssertionError(
                f"Process exited early (code={proc.returncode}) while waiting for {desc}\n"
                f"stdout:\n{out.decode(errors='replace')}\nstderr:\n{err.decode(errors='replace')}"
            )
        time.sleep(interval_s)
    extra = ""
    if proc is not None:
        out, err = _terminate(proc)
        extra = f"\nstdout:\n{out}\nstderr:\n{err}"
    raise AssertionError(f"Timed out after {timeout_s}s waiting for {desc}{extra}")


def _make_email_env(
    home_dir: Path,
    openai_base_url: str,
    *,
    agents_marker: str = "EMAIL_E2E_AGENTS_MARKER",
) -> tuple[dict[str, str], Path]:
    quartz_dir = home_dir / ".quartz"
    quartz_dir.mkdir(parents=True, exist_ok=True)
    sessions_dir = quartz_dir / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    (quartz_dir / "config.json").write_text(
        json.dumps({"provider": "custom", "model": "mock-model"}),
        encoding="utf-8",
    )
    auth_file = quartz_dir / "auth.json"
    auth_file.write_text(
        json.dumps({"custom": {"api_key": "sk-email-e2e", "base_url": openai_base_url}}),
        encoding="utf-8",
    )
    os.chmod(auth_file, 0o600)

    (quartz_dir / "AGENTS.md").write_text(f"{agents_marker}\n", encoding="utf-8")

    pw_file = home_dir / "jmap.password"
    pw_file.write_text("mock-jmap-pw\n", encoding="utf-8")
    os.chmod(pw_file, 0o600)

    env = os.environ.copy()
    for key in ("QUARTZ_DB_PATH", "QUARTZ_CONFIG_FILE", "QUARTZ_SETTINGS_FILE", "QUARTZ_TRACE_FILE", "SESSION_DIR"):
        env.pop(key, None)
    env["HOME"] = str(home_dir)
    env["SESSION_DIR"] = str(sessions_dir)
    env["QUARTZ_AUTH_FILE"] = str(auth_file)
    return env, pw_file


class _FullMockJMAPServer:
    """Thread-safe mock JMAP server supporting discovery, mail, upload, download, and SSE."""

    def __init__(self, inbox_address: str = "quartz@example.test") -> None:
        self.inbox_address = inbox_address
        self.account_id = "acct-e2e"
        self.inbox_id = "mb-inbox"
        self.sent_id = "mb-sent"
        self.junk_id = "mb-junk"
        self.identity_id = "id-e2e"

        self._lock = threading.Lock()
        self.emails: list[dict[str, Any]] = []
        self.blobs: dict[str, tuple[bytes, str]] = {}
        self.uploaded_blobs: list[dict[str, Any]] = []
        self.created_emails: list[dict[str, Any]] = []
        self.updated_keywords: list[tuple[str, dict[str, Any]]] = []
        self.submissions: list[dict[str, Any]] = []
        self.state_seq = 1
        self._sse_cond = threading.Condition(self._lock)
        self._sse_events: list[str] = []
        self._closed = False

        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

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
                path = self.path.split("?", 1)[0]
                if path == "/.well-known/jmap":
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
                            "uploadUrl": f"{base}/jmap/upload/{{accountId}}",
                            "downloadUrl": f"{base}/jmap/download/{{accountId}}/{{blobId}}/{{name}}",
                            "eventSourceUrl": f"{base}/jmap/events",
                            "state": str(outer.state_seq),
                        },
                    )
                    return

                if path.startswith("/jmap/download/"):
                    parts = path.split("/")
                    # /jmap/download/{accountId}/{blobId}/{name}
                    blob_id = parts[4] if len(parts) > 4 else ""
                    with outer._lock:
                        blob = outer.blobs.get(blob_id)
                    if blob is None:
                        self._send_json(404, {"error": "blob not found", "path": path, "blob_id": blob_id})
                        return
                    data, content_type = blob
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                if path == "/jmap/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        # Send initial ping comment so client marks SSE healthy.
                        self.wfile.write(b": connected\n\n")
                        self.wfile.flush()
                        idx = 0
                        while True:
                            with outer._sse_cond:
                                if outer._closed:
                                    break
                                if idx >= len(outer._sse_events):
                                    outer._sse_cond.wait(timeout=0.5)
                                if outer._closed:
                                    break
                                pending = outer._sse_events[idx:]
                                idx = len(outer._sse_events)
                            for ev in pending:
                                self.wfile.write(ev.encode("utf-8"))
                                self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    return

                self._send_json(404, {"error": f"not found: {path}"})

            def do_POST(self) -> None:
                path = self.path.split("?", 1)[0]
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length > 0 else b""

                if path.startswith("/jmap/upload/"):
                    content_type = self.headers.get("Content-Type", "application/octet-stream")
                    with outer._lock:
                        blob_id = f"blob-up-{len(outer.uploaded_blobs) + 1}"
                        outer.blobs[blob_id] = (raw_body, content_type)
                        outer.uploaded_blobs.append(
                            {
                                "blobId": blob_id,
                                "type": content_type,
                                "data": raw_body,
                                "size": len(raw_body),
                            }
                        )
                    self._send_json(
                        201,
                        {
                            "accountId": outer.account_id,
                            "blobId": blob_id,
                            "type": content_type,
                            "size": len(raw_body),
                        },
                    )
                    return

                if path != "/jmap/api":
                    self._send_json(404, {"error": f"not found: {path}"})
                    return

                body = json.loads(raw_body.decode("utf-8"))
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
                                            "name": "Quartz",
                                            "email": outer.inbox_address,
                                        }
                                    ],
                                    "notFound": [],
                                },
                                call_id,
                            ]
                        )
                    elif name == "Email/query":
                        with outer._lock:
                            ids = [e["id"] for e in outer.emails]
                            state = str(outer.state_seq)
                        responses.append(
                            [
                                "Email/query",
                                {
                                    "accountId": outer.account_id,
                                    "queryState": state,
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
                        with outer._lock:
                            found = [e for e in outer.emails if not want or e["id"] in want]
                            state = str(outer.state_seq)
                        responses.append(
                            [
                                "Email/get",
                                {
                                    "accountId": outer.account_id,
                                    "state": state,
                                    "list": found,
                                    "notFound": [],
                                },
                                call_id,
                            ]
                        )
                    elif name == "Email/set":
                        created = {}
                        updated = {}
                        with outer._lock:
                            for cid, obj in (args.get("create") or {}).items():
                                eid = f"out-{len(outer.created_emails) + 1}"
                                rec = dict(obj)
                                rec["_id"] = eid
                                # Real JMAP servers assign threadId by matching inReplyTo/references.
                                in_reply_to = set(obj.get("inReplyTo") or [])
                                assigned_tid = obj.get("threadId")
                                if not assigned_tid and in_reply_to:
                                    for existing in outer.emails:
                                        if set(existing.get("messageId") or []) & in_reply_to:
                                            assigned_tid = existing.get("threadId")
                                            break
                                if not assigned_tid:
                                    assigned_tid = f"T-{eid}"
                                rec["threadId"] = assigned_tid
                                outer.created_emails.append(rec)
                                created[cid] = {
                                    "id": eid,
                                    "threadId": assigned_tid,
                                }
                            for eid, patch in (args.get("update") or {}).items():
                                outer.updated_keywords.append((eid, patch or {}))
                                updated[eid] = None
                            outer.state_seq += 1
                            new_state = str(outer.state_seq)
                        responses.append(
                            [
                                "Email/set",
                                {
                                    "accountId": outer.account_id,
                                    "oldState": str(int(new_state) - 1),
                                    "newState": new_state,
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
                        with outer._lock:
                            for cid, obj in (args.get("create") or {}).items():
                                sid = f"sub-{len(outer.submissions) + 1}"
                                outer.submissions.append(obj)
                                created[cid] = {"id": sid}
                            outer.state_seq += 1
                            new_state = str(outer.state_seq)
                        responses.append(
                            [
                                "EmailSubmission/set",
                                {
                                    "accountId": outer.account_id,
                                    "oldState": str(int(new_state) - 1),
                                    "newState": new_state,
                                    "created": created,
                                    "notCreated": {},
                                },
                                call_id,
                            ]
                        )
                    else:
                        responses.append(
                            ["error", {"type": "unknownMethod", "description": name}, call_id]
                        )

                with outer._lock:
                    state = str(outer.state_seq)
                self._send_json(
                    200,
                    {"sessionState": state, "methodResponses": responses},
                )

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def add_inbound_email(
        self,
        *,
        msg_id: str,
        thread_id: str,
        sender: str = "user@example.test",
        subject: str = "Parity test",
        body_text: str = "Please inspect the attached screenshot.",
        in_reply_to: list[str] | None = None,
        references: list[str] | None = None,
        png_attachment_name: str | None = None,
        notify_sse: bool = False,
    ) -> None:
        attachments: list[dict[str, Any]] = []
        with self._lock:
            if png_attachment_name:
                blob_id = f"blob-in-{len(self.blobs) + 1}"
                self.blobs[blob_id] = (PNG_1X1, "image/png")
                attachments.append(
                    {
                        "partId": "att1",
                        "blobId": blob_id,
                        "type": "image/png",
                        "name": png_attachment_name,
                        "size": len(PNG_1X1),
                        "disposition": "attachment",
                    }
                )
            email_obj: dict[str, Any] = {
                "id": msg_id,
                "threadId": thread_id,
                "messageId": [f"{msg_id}@example.test"],
                "mailboxIds": {self.inbox_id: True},
                "from": [{"name": "User", "email": sender}],
                "to": [{"email": self.inbox_address}],
                "subject": subject,
                "receivedAt": "2026-12-29T11:00:00Z",
                "keywords": {},
                "headers": [
                    {
                        "name": "Authentication-Results",
                        "value": "mail.example.test; spf=pass dkim=pass",
                    },
                ],
                "textBody": [{"partId": "p1", "type": "text/plain"}],
                "htmlBody": [],
                "attachments": attachments,
                "bodyValues": {"p1": {"value": body_text}},
            }
            if in_reply_to:
                email_obj["inReplyTo"] = in_reply_to
            if references:
                email_obj["references"] = references
            self.emails.append(email_obj)
            self.state_seq += 1
            if notify_sse:
                payload = json.dumps(
                    {
                        "@type": "StateChange",
                        "changed": {
                            self.account_id: {"Email": str(self.state_seq)},
                        },
                    }
                )
                self._sse_events.append(f"event: state\ndata: {payload}\n\n")
                self._sse_cond.notify_all()

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        with self._sse_cond:
            self._closed = True
            self._sse_cond.notify_all()
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)


class _ScriptedSSEServer:
    """Local OpenAI-compatible SSE server with a responder callback."""

    def __init__(self, responder: Callable[[dict[str, Any], int], bytes]) -> None:
        self.responder = responder
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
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
                with outer._lock:
                    idx = len(outer.requests)
                    outer.requests.append(body)
                payload = outer.responder(body, idx)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(payload)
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


def _sse_text(model: str, text: str) -> bytes:
    c1 = {
        "id": "chatcmpl-email-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}],
    }
    c2 = {
        "id": "chatcmpl-email-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }
    return f"data: {json.dumps(c1)}\n\ndata: {json.dumps(c2)}\n\ndata: [DONE]\n\n".encode()


def _sse_tool_call(model: str, tool_name: str, args_dict: dict[str, Any]) -> bytes:
    c1 = {
        "id": "chatcmpl-email-tc-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_email_attach_1",
                            "type": "function",
                            "function": {"name": tool_name, "arguments": json.dumps(args_dict)},
                        }
                    ],
                },
                "finish_reason": None,
            }
        ],
    }
    c2 = {
        "id": "chatcmpl-email-tc-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
    }
    return f"data: {json.dumps(c1)}\n\ndata: {json.dumps(c2)}\n\ndata: [DONE]\n\n".encode()


def _reply_text_blob(email_obj: dict[str, Any]) -> str:
    body_values = email_obj.get("bodyValues") or {}
    return "\n".join(str(v.get("value", "")) for v in body_values.values() if isinstance(v, dict))


def test_quartz_email_daemon_e2e(tmp_path: Path) -> None:
    """Full email daemon E2E: AGENTS.md + PNG image_url + interim ack + attach() + no duplicate on restart."""
    go_bin = _require_go_binary()
    jmap = _FullMockJMAPServer("quartz@example.test")
    jmap.add_inbound_email(
        msg_id="in-email-1",
        thread_id="T-email-1",
        sender="user@example.test",
        subject="Screenshot check",
        body_text="Please inspect shot.png and attach a report.",
        png_attachment_name="shot.png",
    )
    jmap.start()

    def llm_responder(body: dict[str, Any], idx: int) -> bytes:
        model = body.get("model", "mock-model")
        if idx == 0:
            # Delay past --ack-after 0.15 so the gateway emits the interim ack reply.
            time.sleep(0.28)
            tools = body.get("tools") or []
            names = [t.get("function", {}).get("name", "") for t in tools if isinstance(t, dict)]
            tool_name = "python" if "python" in names else (names[0] if names else "python")
            code = (
                "p = scratch() / 'report.txt'\n"
                "p.write_text('parity-attach-body', encoding='utf-8')\n"
                "attach(p)\n"
                "print('attached')\n"
            )
            return _sse_tool_call(model, tool_name, {"code": code})
        return _sse_text(model, "email-e2e-reply-ok")

    llm = _ScriptedSSEServer(llm_responder)
    llm.start()

    home_dir = tmp_path / "home"
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True)
    state_db = tmp_path / "state.db"
    env, pw_file = _make_email_env(home_dir, llm.base_url, agents_marker="EMAIL_E2E_AGENTS_MARKER")

    base_cmd = [
        str(go_bin),
        "channel",
        "email",
        "--transport",
        "jmap",
        "--inbox",
        "quartz@example.test",
        "--jmap-url",
        jmap.base_url,
        "--password-file",
        str(pw_file),
        "--allow",
        "user@example.test",
        "--state-db",
        str(state_db),
        "--cwd",
        str(work_dir),
        "--process-backlog",
        "--ack-after",
        "0.15",
    ]

    proc: subprocess.Popen[bytes] | None = None
    proc2: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(base_cmd, env=env, cwd=str(work_dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _wait_until(
            lambda: len(jmap.created_emails) >= 2 and len(jmap.submissions) >= 2,
            timeout_s=12.0,
            proc=proc,
            desc="interim ack + final reply on T-email-1",
        )
        # Allow mark_processed + state.db upsert to complete.
        _wait_until(
            lambda: _thread_exists_in_db(state_db, "T-email-1"),
            timeout_s=5.0,
            proc=proc,
            desc="T-email-1 recorded in state.db",
        )
        _terminate(proc)
        proc = None

        # 1. Assert mock LLM turn 1 received AGENTS.md marker AND base64 image_url for shot.png.
        assert len(llm.requests) >= 2, f"Expected >=2 LLM turns, got {len(llm.requests)}"
        turn1_messages = llm.requests[0].get("messages") or []
        sys_text = "\n".join(str(m.get("content", "")) for m in turn1_messages if m.get("role") == "system")
        assert "EMAIL_E2E_AGENTS_MARKER" in sys_text, f"AGENTS.md marker missing from system prompt:\n{sys_text[:500]}"

        user_parts: list[dict[str, Any]] = []
        for m in turn1_messages:
            if m.get("role") == "user" and isinstance(m.get("content"), list):
                user_parts.extend(p for p in m["content"] if isinstance(p, dict))
        expected_b64 = base64.b64encode(PNG_1X1).decode("ascii")
        image_urls = [
            str((p.get("image_url") or {}).get("url", ""))
            for p in user_parts
            if p.get("type") == "image_url"
        ]
        assert any(url.startswith("data:image/png;base64,") and expected_b64 in url for url in image_urls), (
            f"Expected data:image/png;base64 for shot.png in turn 1 user parts, got: {image_urls!r}"
        )

        # 2. Assert JMAP received exactly 2 replies on T-email-1: interim ack, then final reply + attachment.
        assert len(jmap.created_emails) == 2, f"Expected 2 replies, got {len(jmap.created_emails)}: {jmap.created_emails}"
        ack_email, final_email = jmap.created_emails[0], jmap.created_emails[1]
        assert ack_email.get("threadId") == "T-email-1"
        assert final_email.get("threadId") == "T-email-1"
        assert "still working" in _reply_text_blob(ack_email).lower(), (
            f"Expected interim ack text in first reply, got: {_reply_text_blob(ack_email)!r}"
        )
        assert "email-e2e-reply-ok" in _reply_text_blob(final_email), (
            f"Expected final reply text, got: {_reply_text_blob(final_email)!r}"
        )
        assert final_email.get("inReplyTo") == ["in-email-1@example.test"], (
            f"Unexpected inReplyTo: {final_email.get('inReplyTo')!r}"
        )
        assert "in-email-1@example.test" in (final_email.get("references") or []), (
            f"Unexpected references: {final_email.get('references')!r}"
        )

        assert len(jmap.uploaded_blobs) == 1, f"Expected 1 uploaded blob from attach(), got {len(jmap.uploaded_blobs)}"
        assert jmap.uploaded_blobs[0]["data"] == b"parity-attach-body"
        final_atts = final_email.get("attachments") or []
        assert any(a.get("blobId") == jmap.uploaded_blobs[0]["blobId"] for a in final_atts), (
            f"Final email missing uploaded attachment blob: {final_atts!r}"
        )

        # 3. Restart with same state.db and assert NO duplicate reply is sent.
        proc2 = subprocess.Popen(base_cmd, env=env, cwd=str(work_dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(0.5)
        assert proc2.poll() is None, "Restarted daemon exited unexpectedly"
        assert len(jmap.created_emails) == 2, (
            f"Restart sent duplicate reply! Total created={len(jmap.created_emails)}"
        )
        _terminate(proc2)
        proc2 = None
    finally:
        if proc is not None:
            _terminate(proc)
        if proc2 is not None:
            _terminate(proc2)
        llm.stop()
        jmap.stop()


def _thread_exists_in_db(db_path: Path, thread_id: str) -> bool:
    if not db_path.is_file():
        return False
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.execute("SELECT 1 FROM threads WHERE thread_id = ?", (thread_id,))
        return cur.fetchone() is not None
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


_FAKE_ACP_SCRIPT = r"""
import json
import sys
from pathlib import Path

log_path = Path(sys.argv[1])
counter = 0

def log(rec):
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
        fh.flush()

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}
    log({"method": method, "id": req_id, "params": params})

    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "fake-acp", "version": "1.0"},
                "agentCapabilities": {"loadSession": True},
                "authMethods": [],
            },
        })
    elif method == "session/new":
        counter += 1
        sid = f"acp-sess-{counter}"
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"sessionId": sid},
        })
    elif method == "session/load":
        sid = params.get("sessionId") or "acp-sess-loaded"
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"sessionId": sid},
        })
    elif method == "session/prompt":
        sid = params.get("sessionId")
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"acp-reply-for-{sid}"},
                },
            },
        })
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"stopReason": "end_turn"},
        })
    elif req_id is not None:
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
"""


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def test_agy_acp_direct_email_e2e(tmp_path: Path) -> None:
    """ACP-direct email E2E: Turn 1 creates ACP session + sends PNG image block; Turn 2 reuses sessionId."""
    go_bin = _require_go_binary()
    jmap = _FullMockJMAPServer("agy@example.test")
    jmap.add_inbound_email(
        msg_id="in-acp-1",
        thread_id="T-acp-1",
        sender="user@example.test",
        subject="ACP parity thread",
        body_text="First ACP turn with image.",
        png_attachment_name="acp_shot.png",
    )
    jmap.start()

    home_dir = tmp_path / "home"
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True)
    state_db = tmp_path / "acp_state.db"
    env, pw_file = _make_email_env(home_dir, "http://127.0.0.1:1/v1")

    fake_acp_py = tmp_path / "fake_acp.py"
    fake_acp_py.write_text(_FAKE_ACP_SCRIPT, encoding="utf-8")
    rpc_log = tmp_path / "acp_rpc.jsonl"
    acp_cmd = f"{sys.executable} {fake_acp_py} {rpc_log}"

    cmd = [
        str(go_bin),
        "channel",
        "email",
        "--transport",
        "jmap",
        "--inbox",
        "agy@example.test",
        "--jmap-url",
        jmap.base_url,
        "--password-file",
        str(pw_file),
        "--allow",
        "user@example.test",
        "--state-db",
        str(state_db),
        "--cwd",
        str(work_dir),
        "--acp-direct",
        "--acp-agent",
        acp_cmd,
        "--process-backlog",
        "--ack-after",
        "0",
    ]

    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(cmd, env=env, cwd=str(work_dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _wait_until(
            lambda: len(jmap.created_emails) >= 1 and len(jmap.submissions) >= 1,
            timeout_s=10.0,
            proc=proc,
            desc="ACP Turn 1 reply on T-acp-1",
        )
        _wait_until(
            lambda: _thread_exists_in_db(state_db, "T-acp-1"),
            timeout_s=5.0,
            proc=proc,
            desc="T-acp-1 persisted in acp_state.db",
        )

        # Verify Turn 1 RPCs: session/new + session/prompt containing an image block.
        events1 = _read_jsonl(rpc_log)
        new_calls = [e for e in events1 if e.get("method") == "session/new"]
        prompt_calls1 = [e for e in events1 if e.get("method") == "session/prompt"]
        assert len(new_calls) == 1, f"Expected 1 session/new on Turn 1, got {events1!r}"
        assert len(prompt_calls1) == 1, f"Expected 1 session/prompt on Turn 1, got {events1!r}"

        expected_b64 = base64.b64encode(PNG_1X1).decode("ascii")
        prompt_blocks1 = prompt_calls1[0]["params"].get("prompt") or []
        image_blocks = [b for b in prompt_blocks1 if isinstance(b, dict) and b.get("type") == "image"]
        assert any(
            b.get("mimeType") == "image/png" and b.get("data") == expected_b64 for b in image_blocks
        ), f"Expected PNG image block in ACP Turn 1 prompt, got: {prompt_blocks1!r}"

        first_reply = jmap.created_emails[0]
        assert first_reply.get("threadId") == "T-acp-1"
        assert "acp-reply-for-acp-sess-1" in _reply_text_blob(first_reply)
        persisted_acp_sid = prompt_calls1[0]["params"]["sessionId"]
        assert persisted_acp_sid == "acp-sess-1"

        # Inject Turn 2 on the SAME thread T-acp-1 via JMAP SSE StateChange.
        jmap.add_inbound_email(
            msg_id="in-acp-2",
            thread_id="T-acp-1",
            sender="user@example.test",
            subject="Re: ACP parity thread",
            body_text="Second ACP turn on same thread.",
            in_reply_to=["in-acp-1@example.test"],
            references=["in-acp-1@example.test"],
            notify_sse=True,
        )
        _wait_until(
            lambda: len(jmap.created_emails) >= 2 and len(jmap.submissions) >= 2,
            timeout_s=10.0,
            proc=proc,
            desc="ACP Turn 2 reply on T-acp-1",
        )

        events2 = _read_jsonl(rpc_log)
        prompt_calls2 = [e for e in events2 if e.get("method") == "session/prompt"]
        assert len(prompt_calls2) == 2, f"Expected 2 session/prompt calls total, got {events2!r}"
        turn2_sid = prompt_calls2[1]["params"]["sessionId"]
        assert turn2_sid == persisted_acp_sid, (
            f"Expected Turn 2 to reuse persisted ACP sessionId {persisted_acp_sid!r}, got {turn2_sid!r}"
        )
        second_reply = jmap.created_emails[1]
        assert second_reply.get("threadId") == "T-acp-1"
        assert f"acp-reply-for-{persisted_acp_sid}" in _reply_text_blob(second_reply)
    finally:
        if proc is not None:
            _terminate(proc)
        jmap.stop()
