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


def test_acp_turn_view_emits_plan_update() -> None:
    emitted: list[tuple[str, dict[str, Any]]] = []
    view = _AcpTurnView("sess-1", lambda sid, upd: emitted.append((sid, upd)))
    view.on_todo(
        [
            {"text": "First step", "status": "completed"},
            {"text": "Second step", "status": "active"},
            {"text": "Third step", "status": "pending"},
            {"text": "  ", "status": "pending"},
        ]
    )
    assert emitted == [
        (
            "sess-1",
            {
                "sessionUpdate": "plan",
                "entries": [
                    {"content": "First step", "status": "completed", "priority": "medium"},
                    {"content": "Second step", "status": "in_progress", "priority": "medium"},
                    {"content": "Third step", "status": "pending", "priority": "medium"},
                ],
            },
        )
    ]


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
        srv.notify_wake("sess-bg")
        await asyncio.sleep(0.2)
        wakes = _wakes()
        assert len(wakes) == 1
        assert "[cron id:cron-1" in wakes[0]["notice"]
        assert len(kernel.events) == 1  # peek only, not drained
        saved = json.loads(wake_path.read_text(encoding="utf-8"))
        assert saved["session_id"] == "sess-bg" and saved["pending"] is True

        await asyncio.sleep(0.6)
        assert len(_wakes()) == 1  # same batch does not re-push

        kernel.drain_events()
        srv.notify_wake("sess-bg")
        await asyncio.sleep(0.2)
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


def test_acp_batched_writer_backpressure_does_not_stall_cancel(tmp_path: Path) -> None:
    """A blocked/slow stdout writer must not stall session/cancel on the event loop."""
    import threading
    import time

    from quartz.acp_server import _BatchedLineWriter
    from quartz.core.loop import AbortSignal

    release_write = threading.Event()
    write_started = threading.Event()
    written_chunks: list[bytes] = []

    def _slow_write(data: bytes) -> None:
        write_started.set()
        release_write.wait(timeout=2.0)
        written_chunks.append(data)

    writer = _BatchedLineWriter(write_batch=_slow_write)
    rt = _make_fake_runtime(session_id="sess-bp")
    srv = AcpServer(
        default_cwd=tmp_path,
        runtime_builder=lambda _opts: (rt, False),
        write_line=writer.enqueue,
    )
    srv._writer = writer

    async def _run() -> None:
        await srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        slot = srv._sessions["sess-bp"]
        abort = AbortSignal()
        slot.abort = abort

        # Queue a burst of large messages (> 64 KiB total) while writer is stalled.
        t0 = time.monotonic()
        for i in range(10):
            srv._emit_update(
                "sess-bp",
                {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"{i}:" + "x" * 16_384}},
            )
        enqueue_ms = (time.monotonic() - t0) * 1000
        assert write_started.wait(timeout=1.0)
        assert enqueue_ms < 50.0, f"enqueue stalled event loop for {enqueue_ms:.1f} ms"

        # session/cancel must fire immediately while stdout write is still blocked.
        t_cancel = time.monotonic()
        srv.dispatch_message({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "sess-bp"}})
        cancel_ms = (time.monotonic() - t_cancel) * 1000
        assert abort.is_set()
        assert cancel_ms < 5.0, f"session/cancel stalled for {cancel_ms:.1f} ms"

        release_write.set()
        await srv.close()

    asyncio.run(_run())
    assert written_chunks
    merged = b"".join(written_chunks).decode("utf-8")
    assert '"sessionUpdate":"agent_message_chunk"' in merged


def test_acp_stdin_no_head_of_line_blocking_for_cancel(tmp_path: Path) -> None:
    """Slow session/new must not delay session/cancel via dispatch_message()."""
    import threading
    import time

    from quartz.core.loop import AbortSignal

    new_gate = threading.Event()
    new_entered = threading.Event()
    sent: list[dict[str, Any]] = []
    existing_rt = _make_fake_runtime(session_id="sess-active")

    def _builder(opts: BootstrapOptions) -> tuple[Any, bool]:
        if opts.resume_id == "sess-active":
            return existing_rt, True
        new_entered.set()
        new_gate.wait(timeout=2.0)
        return _make_fake_runtime(session_id="sess-slow"), False

    srv = AcpServer(
        default_cwd=tmp_path,
        runtime_builder=_builder,
        write_line=lambda line: sent.append(json.loads(line)),
    )

    async def _run() -> None:
        await srv.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "session/load", "params": {"sessionId": "sess-active"}}
        )
        abort = AbortSignal()
        srv._sessions["sess-active"].abort = abort

        srv.dispatch_message({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        await asyncio.sleep(0.02)
        assert new_entered.is_set()

        t0 = time.monotonic()
        srv.dispatch_message({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "sess-active"}})
        cancel_ms = (time.monotonic() - t0) * 1000
        assert abort.is_set()
        assert cancel_ms < 20.0, f"cancel waited behind session/new: {cancel_ms:.1f} ms"

        new_gate.set()
        await asyncio.gather(*list(srv._tasks))
        await srv.close()

    asyncio.run(_run())
    assert any(m.get("id") == 2 and m["result"]["sessionId"] == "sess-slow" for m in sent)


def test_acp_bg_watcher_zero_poll_when_idle(tmp_path: Path) -> None:
    """_bg_watcher_loop must perform zero polling wakeups while idle."""
    from quartz.kernel.base import BaseKernel

    class _CountingKernel(BaseKernel):
        def __init__(self, cwd: Path) -> None:
            super().__init__(cwd)
            self.wait_calls = 0
            self.peek_calls = 0

        def start(self, timeout: float = 10.0) -> None:
            pass

        def close(self) -> None:
            self.wake_event_waiters(result=False)

        def peek_events(self) -> list[dict[str, Any]]:
            self.peek_calls += 1
            return super().peek_events()

        async def wait_event(self, timeout: float | None = None) -> bool:
            self.wait_calls += 1
            return await super().wait_event(timeout=timeout)

    kernel = _CountingKernel(tmp_path)
    rt = _fake_rt_with_kernel(kernel, session_id="sess-zero-poll")
    srv = AcpServer(
        default_cwd=tmp_path,
        runtime_builder=lambda _opts: (rt, False),
        write_line=lambda _line: None,
    )

    async def _run() -> None:
        await srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        await asyncio.sleep(0.05)
        kernel.wait_calls = 0
        kernel.peek_calls = 0
        await asyncio.sleep(0.6)
        assert kernel.wait_calls == 0
        assert kernel.peek_calls == 0
        await srv.close()

    asyncio.run(_run())
