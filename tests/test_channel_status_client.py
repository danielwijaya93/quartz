"""Tests for Python channel live progress streaming & quartz sudo approval routing."""

from __future__ import annotations

import asyncio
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
