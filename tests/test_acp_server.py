"""Tests for the stdio JSON-RPC 2.0 ACP server (`quartz acp-serve`)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from quartz.acp_server import AcpServer, _AcpTurnView, _blocks_to_user_content, _code_title
from quartz.bootstrap import BootstrapOptions
from quartz.core.turn import TurnOutcome, TurnStatus
from quartz.errors import SessionNotFoundError
from quartz.kernel.base import CellResult
from quartz.kernel.fake import FakeKernel
from quartz.settings import Settings


def _make_fake_runtime(session_id: str = "sess-1", model: str = "test-model") -> Any:
    rt = MagicMock()
    rt.active_session.id = session_id
    rt.model = model
    rt.messages = []
    rt.kernel = MagicMock()
    return rt


def test_code_title_and_blocks_conversion() -> None:
    assert _code_title("# comment\nprint('hi')\n") == "print('hi')"
    assert _code_title("# only comment") == "ipython"
    assert _blocks_to_user_content([{"type": "text", "text": "hello"}]) == "hello"
    parts = _blocks_to_user_content(
        [
            {"type": "text", "text": "look"},
            {"type": "image", "mimeType": "image/jpeg", "data": "QUFB"},
        ]
    )
    assert isinstance(parts, list)
    assert parts[0] == {"type": "text", "text": "look"}
    assert parts[1] == {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUFB"}}


def test_acp_turn_view_forwards_attach_file_meta() -> None:
    emitted: list[tuple[str, dict[str, Any]]] = []
    view = _AcpTurnView("sess-1", lambda sid, upd: emitted.append((sid, upd)))
    view.on_tool_result(
        "tc-1",
        CellResult(
            ok=True,
            stdout="ok\n",
            stderr="",
            result=None,
            files=[
                {"path": "/tmp/shot.png", "name": "shot.png", "mime_type": "image/png", "size": 166261},
                {"name": "no-path.png"},
            ],
        ),
    )
    assert emitted[-1][0] == "sess-1"
    assert emitted[-1][1]["_meta"] == {
        "quartzAttachments": [{"path": "/tmp/shot.png", "name": "shot.png", "mime_type": "image/png", "size": 166261}]
    }
    view.on_tool_result("tc-2", CellResult(ok=True, stdout="ok\n", stderr="", result=None))
    assert "_meta" not in emitted[-1][1]


def test_acp_server_lifecycle_and_streaming(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sent: list[dict[str, Any]] = []
    created_opts: list[BootstrapOptions] = []

    def _builder(opts: BootstrapOptions) -> tuple[Any, bool]:
        created_opts.append(opts)
        if opts.resume_id == "missing":
            raise SessionNotFoundError("session missing not found")
        return _make_fake_runtime(session_id=opts.resume_id or "sess-new"), bool(opts.resume_id)

    async def _fake_run_turn(rt: Any, view: Any, *, abort_event: Any = None, **_kw: Any) -> TurnOutcome:
        view.on_tool_call("tc-1", "print('hello')")
        view.on_tool_result("tc-1", CellResult(ok=True, stdout="hello\n", stderr="", result=None))
        view.on_text_delta("Done!")
        return TurnOutcome(status=TurnStatus.OK)

    monkeypatch.setattr("quartz.acp_server.run_interactive_turn", _fake_run_turn)

    srv = AcpServer(
        default_cwd=tmp_path,
        provider="openai",
        model="gpt-5",
        effort="high",
        runtime_builder=_builder,
        write_line=lambda line: sent.append(json.loads(line)),
    )

    async def _run() -> None:
        await srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        await srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        await srv.handle_message(
            {"jsonrpc": "2.0", "id": 3, "method": "session/load", "params": {"sessionId": "missing"}}
        )
        await srv.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/prompt",
                "params": {"sessionId": "sess-new", "prompt": [{"type": "text", "text": "hi"}]},
            }
        )
        await asyncio.gather(*list(srv._tasks))
        await srv.handle_message(
            {"jsonrpc": "2.0", "id": 5, "method": "session/close", "params": {"sessionId": "sess-new"}}
        )
        await srv.close()

    asyncio.run(_run())

    by_id = {m["id"]: m for m in sent if "id" in m}
    assert by_id[1]["result"]["agentInfo"]["name"] == "quartz"
    assert by_id[2]["result"]["sessionId"] == "sess-new"
    assert created_opts[0].channel is True
    assert created_opts[0].origin == "channel"
    assert by_id[3]["error"]["code"] == -32002
    assert by_id[4]["result"] == {"stopReason": "end_turn"}
    assert by_id[5]["result"] == {}

    updates = [m["params"]["update"] for m in sent if m.get("method") == "session/update"]
    kinds = [u["sessionUpdate"] for u in updates]
    assert kinds == ["tool_call", "tool_call_update", "agent_message_chunk"]
    assert updates[0]["title"] == "print('hello')"
    assert updates[1]["status"] == "completed"
    assert updates[2]["content"]["text"] == "Done!"


def _fake_rt_with_kernel(kernel: Any, session_id: str = "sess-bg") -> Any:
    rt = MagicMock()
    rt.active_session.id = session_id
    rt.model = "test-model"
    rt.messages = []
    rt.kernel = kernel
    return rt


def test_acp_bg_watcher_pushes_wake_and_writes_wake_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QUARTZ_WAKE_DIR", str(tmp_path / "wakes"))
    sent: list[dict[str, Any]] = []
    kernel = FakeKernel(cwd=tmp_path)
    rt = _fake_rt_with_kernel(kernel)
    srv = AcpServer(
        default_cwd=tmp_path,
        runtime_builder=lambda _opts: (rt, False),
        write_line=lambda line: sent.append(json.loads(line)),
    )

    def _wakes() -> list[dict[str, Any]]:
        return [
            m["params"]["update"]
            for m in sent
            if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "quartz_bg_wake"
        ]

    wake_path = tmp_path / "wakes" / "sess-bg.json"

    async def _run() -> None:
        await srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        await asyncio.sleep(0.4)
        assert _wakes() == []
        assert not wake_path.exists()

        kernel.events.append(
            {
                "type": "event",
                "event": "cron_fire",
                "id": "cron-1",
                "schedule": "10m",
                "prompt": "Check progress and email the user",
                "runs": 1,
                "max_runs": None,
                "fired_at": "2026-12-31T15:00:00+00:00",
            }
        )
        await asyncio.sleep(0.8)
        wakes = _wakes()
        assert len(wakes) == 1
        assert "[cron id:cron-1" in wakes[0]["notice"]
        assert len(kernel.events) == 1  # peek only, not drained
        saved = json.loads(wake_path.read_text(encoding="utf-8"))
        assert saved["session_id"] == "sess-bg" and saved["pending"] is True

        await asyncio.sleep(0.6)
        assert len(_wakes()) == 1  # same batch does not re-push

        kernel.drain_events()
        await asyncio.sleep(0.5)
        saved = json.loads(wake_path.read_text(encoding="utf-8"))
        assert saved["pending"] is False
        await srv.close()

    asyncio.run(_run())


def test_acp_internal_wake_precheck_skips_model_when_idle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sent: list[dict[str, Any]] = []
    kernel = FakeKernel(cwd=tmp_path)
    rt = _fake_rt_with_kernel(kernel, session_id="sess-idle")
    turn_calls: list[Any] = []

    async def _fake_run_turn(rt_: Any, view: Any, *, abort_event: Any = None, **_kw: Any) -> TurnOutcome:
        turn_calls.append(rt_)
        return TurnOutcome(status=TurnStatus.OK)

    monkeypatch.setattr("quartz.acp_server.run_interactive_turn", _fake_run_turn)
    monkeypatch.setattr("quartz.acp_server.load_settings", lambda: Settings(no_reply_enabled=True))
    srv = AcpServer(
        default_cwd=tmp_path,
        runtime_builder=lambda _opts: (rt, False),
        write_line=lambda line: sent.append(json.loads(line)),
    )

    async def _run() -> None:
        await srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        await srv.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": "sess-idle",
                    "prompt": [
                        {"type": "text", "text": "quartz-internal-wake"},
                        {"type": "text", "text": "[quartz background wake] stale alarm"},
                    ],
                },
            }
        )
        await asyncio.gather(*list(srv._tasks))
        await srv.close()

    asyncio.run(_run())
    assert turn_calls == []
    assert rt.messages == []
    by_id = {m["id"]: m for m in sent if "id" in m}
    assert by_id[2]["result"] == {"stopReason": "end_turn"}
    chunks = [
        m["params"]["update"]["content"]["text"]
        for m in sent
        if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
    ]
    assert chunks == ["NO_REPLY"]


def test_acp_internal_wake_precheck_runs_turn_when_no_reply_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sent: list[dict[str, Any]] = []
    kernel = FakeKernel(cwd=tmp_path)
    rt = _fake_rt_with_kernel(kernel, session_id="sess-idle")
    turn_calls: list[Any] = []

    async def _fake_run_turn(rt_: Any, view: Any, *, abort_event: Any = None, **_kw: Any) -> TurnOutcome:
        turn_calls.append(rt_)
        return TurnOutcome(status=TurnStatus.OK)

    monkeypatch.setattr("quartz.acp_server.run_interactive_turn", _fake_run_turn)
    monkeypatch.setattr("quartz.acp_server.load_settings", lambda: Settings(no_reply_enabled=False))
    srv = AcpServer(
        default_cwd=tmp_path,
        runtime_builder=lambda _opts: (rt, False),
        write_line=lambda line: sent.append(json.loads(line)),
    )

    async def _run() -> None:
        await srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        await srv.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": "sess-idle",
                    "prompt": [
                        {"type": "text", "text": "quartz-internal-wake"},
                        {"type": "text", "text": "[quartz background wake] stale alarm"},
                    ],
                },
            }
        )
        await asyncio.gather(*list(srv._tasks))
        await srv.close()

    asyncio.run(_run())
    assert turn_calls == [rt]
    assert rt.messages
    chunks = [
        m["params"]["update"]["content"]["text"]
        for m in sent
        if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
    ]
    assert "NO_REPLY" not in chunks
