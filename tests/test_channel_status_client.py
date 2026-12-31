"""Tests for Python channel live progress streaming & quartz sudo approval routing."""

from __future__ import annotations

import asyncio
import http.server
import json
import socketserver
import threading
from pathlib import Path
from typing import Any

import pytest

from quartz.channels.status_client import (
    ProgressTracker,
    StatusClient,
    detect_sudo_approval,
    spawn_post_turn_approval_watcher,
    summarize_ipython_code,
)


class _FakeStatusClient(StatusClient):
    def __init__(self) -> None:
        super().__init__(socket_path="")
        self.progress_calls: list[dict[str, Any]] = []
        self.status_calls: list[tuple[str, str]] = []
        self.deleted: list[str] = []

    def available(self) -> bool:
        return True

    async def upsert_progress(self, payload: dict[str, Any]) -> None:
        self.progress_calls.append(payload)

    async def set_status(self, rfc_message_id: str, status: str) -> None:
        self.status_calls.append((rfc_message_id, status))

    async def delete_progress(self, rfc_message_id: str) -> None:
        self.deleted.append(rfc_message_id)


def test_detect_sudo_approval_variants() -> None:
    res = detect_sudo_approval("pending req12345678 https://sudo.example.com:9443/r/req12345678\n")
    assert res is not None
    req_id, app = res
    assert req_id == "req12345678"
    assert app.url == "https://sudo.example.com:9443/r/req12345678"

    res_json = detect_sudo_approval(
        '{"ok":true,"request_id":"jsonreq9988","url":"https://sudo.example.com/r/jsonreq9988","binary":"/usr/bin/id","reason":"Check"}'
    )
    assert res_json is not None
    assert res_json[0] == "jsonreq9988"
    assert res_json[1].binary == "/usr/bin/id"
    assert res_json[1].reason == "Check"

    assert detect_sudo_approval("pending req12345678 http://evil.example.com/r/req12345678") is None


def test_summarize_ipython_code() -> None:
    assert summarize_ipython_code("# Check git status\n!git status\n") == "Check git status"
    assert summarize_ipython_code("\n  print('hello')  \n") == "print('hello')"


@pytest.mark.asyncio
async def test_progress_tracker_streams_and_routes_sudo() -> None:
    sink = _FakeStatusClient()
    approved = False

    def fake_sudo_status(req_id: str) -> dict[str, Any]:
        assert req_id == "req12345678"
        if approved:
            return {"ok": True, "status": "completed"}
        return {
            "ok": True,
            "status": "pending",
            "resolved_binary": "/usr/bin/systemctl",
            "reason": "Restart service",
            "expires_in": 240,
        }

    tracker = ProgressTracker(
        sink,
        rfc_message_id="<msg-1@example.com>",
        agent_name="Quartz",
        flush_interval_s=0.05,
        sudo_poll_interval_s=0.05,
        sudo_status_fn=fake_sudo_status,
    )
    tracker.start()
    tracker.record_tool_call("tc-1", "# Run tests\n!pytest")
    tracker.record_tool_result("tc-1", ok=True, output="pending req12345678 https://sudo.example.com/r/req12345678")

    for _ in range(40):
        if any(p.get("status") == "qz-needs-approval" for p in sink.progress_calls):
            break
        await asyncio.sleep(0.02)

    needs = [p for p in sink.progress_calls if p.get("status") == "qz-needs-approval"]
    assert needs
    assert needs[-1]["approval"]["binary"] == "/usr/bin/systemctl"
    assert tracker.pending_approval_req_id == "req12345678"

    approved = True
    for _ in range(40):
        if tracker.pending_approval_req_id == "":
            break
        await asyncio.sleep(0.02)
    assert tracker.pending_approval_req_id == ""
    await tracker.close()


@pytest.mark.asyncio
async def test_post_turn_approval_watcher_clears_on_completion() -> None:
    sink = _FakeStatusClient()
    calls = 0

    def fake_status(_req_id: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": True, "status": "pending" if calls == 1 else "completed"}

    task = spawn_post_turn_approval_watcher(
        sink,
        rfc_message_id="<msg-2@example.com>",
        req_id="req99887766",
        poll_interval_s=0.02,
        timeout_s=2.0,
        sudo_status_fn=fake_status,
    )
    await task
    assert sink.deleted == ["<msg-2@example.com>"]
    assert sink.status_calls == [("<msg-2@example.com>", "qz-done")]


class _UnixHTTPServer(socketserver.UnixStreamServer):
    allow_reuse_address = True


def _start_unix_status_server(
    sock_path: Path,
    *,
    status_code: int = 200,
) -> tuple[_UnixHTTPServer, list[tuple[str, str, dict[str, Any]]]]:
    recorded: list[tuple[str, str, dict[str, Any]]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            body = json.loads(raw.decode("utf-8"))
            recorded.append((self.command, self.path, body))
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def do_POST(self) -> None:
            self._handle()

        def do_DELETE(self) -> None:
            self._handle()

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

    server = _UnixHTTPServer(str(sock_path), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, recorded


@pytest.mark.asyncio
async def test_status_client_unix_socket_transport(tmp_path: Path) -> None:
    missing_sock = tmp_path / "missing.sock"
    missing_client = StatusClient(socket_path=str(missing_sock), remote_url="", bearer_token="")
    assert not missing_client.available()
    # Calls against a missing socket are silent no-ops.
    await missing_client.set_status("<msg-x@example.com>", "qz-working")
    await missing_client.upsert_progress({"rfc_message_id": "<msg-x@example.com>", "status": "qz-working"})
    await missing_client.delete_progress("<msg-x@example.com>")

    sock_path = tmp_path / "status.sock"
    server, recorded = _start_unix_status_server(sock_path, status_code=200)
    try:
        client = StatusClient(socket_path=str(sock_path), remote_url="", bearer_token="")
        assert client.available()

        await client.set_status(" <msg-1@example.com> ", " qz-working ")
        await client.upsert_progress(
            {
                "rfc_message_id": "<msg-1@example.com>",
                "status": "qz-working",
                "steps": [{"state": "active", "text": "Running tests"}],
            }
        )
        await client.delete_progress("<msg-1@example.com>")

        # Blank message IDs are ignored without sending requests.
        await client.set_status("   ", "qz-done")
        await client.upsert_progress({"rfc_message_id": "  "})
        await client.delete_progress("")
    finally:
        server.shutdown()
        server.server_close()

    assert recorded == [
        ("POST", "/v1/status", {"rfc_message_id": "<msg-1@example.com>", "status": "qz-working"}),
        (
            "POST",
            "/v1/progress",
            {
                "rfc_message_id": "<msg-1@example.com>",
                "status": "qz-working",
                "steps": [{"state": "active", "text": "Running tests"}],
            },
        ),
        ("DELETE", "/v1/progress", {"rfc_message_id": "<msg-1@example.com>"}),
    ]


@pytest.mark.asyncio
async def test_status_client_unix_socket_non_2xx_raises(tmp_path: Path) -> None:
    sock_path = tmp_path / "err.sock"
    server, recorded = _start_unix_status_server(sock_path, status_code=503)
    try:
        client = StatusClient(socket_path=str(sock_path), remote_url="", bearer_token="")
        with pytest.raises(RuntimeError, match="HTTP 503"):
            await client.set_status("<msg-err@example.com>", "qz-working")
    finally:
        server.shutdown()
        server.server_close()

    assert len(recorded) == 1
