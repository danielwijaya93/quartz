"""Tests for the stdio JSON-RPC 2.0 ACP server (`quartz acp-serve`)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from quartz.acp_server import AcpServer, _blocks_to_user_content, _code_title
from quartz.bootstrap import BootstrapOptions
from quartz.core.turn import TurnOutcome, TurnStatus
from quartz.errors import SessionNotFoundError
from quartz.kernel.base import CellResult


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
