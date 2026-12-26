"""Regression tests for the pre-merge review findings (client/manager/loop)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from quartz.acp.client import AgyAcpClient, SessionResult
from quartz.acp.config import acp_config_from_dict
from quartz.acp.manager import AcpSessionHandle, AgyManager, _TurnAccumulator
from quartz.acp.types import PermissionOption, PermissionRequest, SessionSettings
from quartz.channels.gateway import ChannelTurnView
from quartz.core.acp_loop import make_direct_loop
from quartz.core.loop import TurnUsage
from quartz.core.session import Session
from quartz.core.turn import TurnStatus, run_interactive_turn

FAKE = Path(__file__).parent / "fake_agy.py"


def _manager(tmp_path: Path, behavior: str = "echo", **overrides: object) -> AgyManager:
    config = acp_config_from_dict({"command": "unused-by-tests", **overrides})
    return AgyManager(tmp_path, config, command_argv=(sys.executable, str(FAKE), f"--fake-behavior={behavior}"))


@contextlib.asynccontextmanager
async def _running(tmp_path: Path, behavior: str = "echo", **overrides: object) -> AsyncIterator[AgyManager]:
    manager = _manager(tmp_path, behavior, **overrides)
    try:
        yield manager
    finally:
        await manager.aclose()


def _blocks(text: str) -> list[dict[str, object]]:
    return [{"type": "text", "text": text}]


async def test_close_escalates_to_sigkill_when_sigterm_ignored(tmp_path: Path) -> None:
    client = AgyAcpClient([sys.executable, str(FAKE), "--fake-ignore-sigterm"], cwd=str(tmp_path))
    await client.start()
    assert client._proc is not None
    pid = client._proc.pid
    await client.close()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_abort_enforces_grace_and_drops_wedged_client(tmp_path: Path) -> None:
    manager = _manager(tmp_path, "hang", cancel_grace_s=0.3, timeout_s=30)
    try:
        handle = await manager.ensure_session("thread-1")
        assert manager._client is not None and manager._client._proc is not None
        pid = manager._client._proc.pid
        abort = asyncio.Event()

        async def _abort_soon() -> None:
            await asyncio.sleep(0.3)
            abort.set()

        aborter = asyncio.create_task(_abort_soon())
        started = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(manager.prompt(handle, _blocks("hang please"), abort_event=abort), timeout=10)
        aborter.cancel()
        # Single cancel grace window (~0.3s) + abort delay (0.3s) + teardown,
        # never 2x cancel_grace_s.
        assert time.monotonic() - started < 3.0
        assert manager._client is None
        assert not manager.session_lock("thread-1").locked()
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        await manager.aclose()


async def test_acquire_lock_preset_abort_raises_immediately(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    abort = asyncio.Event()
    abort.set()
    with pytest.raises(asyncio.CancelledError):
        await manager._acquire_prompt_lock(abort, "t-abort")
    assert not manager.session_lock("t-abort").locked()
    await manager.aclose()


async def test_acquire_lock_abort_race_never_leaks(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    lock = manager.session_lock("t-race")
    await lock.acquire()
    abort = asyncio.Event()
    waiter = asyncio.create_task(manager._acquire_prompt_lock(abort, "t-race"))
    await asyncio.sleep(0.1)
    lock.release()
    abort.set()
    acquired = False
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(waiter, timeout=5)
        acquired = True
    if acquired:
        assert lock.locked()
        lock.release()
    else:
        assert not lock.locked()
    await manager.aclose()


async def test_cached_session_mode_change_applies(tmp_path: Path) -> None:
    async with _running(tmp_path) as manager:
        first = await manager.ensure_session("t1", settings=SessionSettings(mode="plan"))
        second = await manager.ensure_session("t1", settings=SessionSettings(mode="auto"))
    assert second.session_id == first.session_id
    assert second.mode == "auto"
    assert second.warnings == ()


async def test_resume_fallback_on_missing_session(tmp_path: Path) -> None:
    async with _running(tmp_path) as manager:
        handle = await manager.ensure_session("t1", resume_session_id="missing-session")
        result = await manager.prompt(handle, _blocks("hello"))
    assert handle.session_id != "missing-session"
    assert handle.session_id.startswith("fake-session-")
    assert "echo: hello" in result.text


async def test_doctor_initializes_once(tmp_path: Path) -> None:
    async with _running(tmp_path, "strict-init") as manager:
        first = await manager.doctor()
        second = await manager.doctor()
    assert first.error is None
    assert second.error is None


async def test_unknown_reverse_request_gets_method_not_found(tmp_path: Path) -> None:
    async with _running(tmp_path, "reverse-unknown") as manager:
        handle = await manager.ensure_session("t1")
        result = await manager.prompt(handle, _blocks("probe"))
    assert "reverse-code:-32601" in result.text


def test_result_truncation_and_tool_only_fallback(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    handle = SimpleNamespace(warnings=(), session_id="s-1")
    acc = _TurnAccumulator()
    acc.feed(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "t1",
            "title": "Run things",
            "kind": "execute",
            "status": "in_progress",
        }
    )
    result = manager._build_result(acc, handle, "end_turn", 0.1)  # type: ignore[arg-type]
    assert result.text.startswith("Completed 1 tool call(s)")

    acc2 = _TurnAccumulator()
    acc2.feed({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "x" * 30_000}})
    result2 = manager._build_result(acc2, handle, "end_turn", 0.1)  # type: ignore[arg-type]
    assert "[truncated]" in result2.text
    assert "result text truncated" in result2.warnings


async def test_cron_and_assistant_last_message_fall_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _manager(tmp_path)
    calls: list[str] = []

    async def _fake_agent_loop(*args, **kwargs):
        calls.append("fallback")
        return ("fallback reply", args[3], 1)

    monkeypatch.setattr("quartz.core.acp_loop.agent_loop", _fake_agent_loop)
    loop = make_direct_loop(manager)
    for messages in (
        [{"role": "user", "content": '[cron id:1 schedule:"* * * * *"]' + chr(10) + "check things"}],
        [{"role": "assistant", "content": "previous reply"}],
    ):
        reply, _updated, _tokens = await loop(None, "m", "", list(messages), None)
        assert reply == "fallback reply"
    assert calls == ["fallback", "fallback"]
    await manager.aclose()


def _runtime(tmp_path: Path, behavior: str, text: str, **overrides: object):
    sessions_dir = tmp_path / "sessions"
    session = Session.create(tmp_path, sessions_dir=sessions_dir)
    messages: list[dict[str, object]] = [{"role": "user", "content": text}]
    rt = SimpleNamespace(
        client=object(),
        model="ignored",
        system_prompt="",
        messages=messages,
        kernel=SimpleNamespace(interrupt=lambda: None),
        max_context_tokens=1048576,
        compact_reserve_tokens=16384,
        keep_recent_tokens=0,
        effort=None,
        progress_every=0,
        usage_stats=TurnUsage(),
        active_session=session,
        total_elapsed_s=0.0,
        turn_count=0,
        meter=True,
    )
    rt.persist = lambda: session.save_messages(rt.messages, compacted=False)
    manager = _manager(tmp_path, behavior, **overrides)
    return rt, session, sessions_dir, manager


async def test_run_interactive_turn_direct_echo_persists_binding(tmp_path: Path) -> None:
    rt, session, sessions_dir, manager = _runtime(tmp_path, "echo", "hello there", mode="plan", thought_level="low")
    try:
        view = ChannelTurnView()
        outcome = await run_interactive_turn(rt, view, loop_fn=make_direct_loop(manager))
    finally:
        await manager.aclose()
    assert outcome.status is TurnStatus.OK
    assert "echo: hello there" in view.final_text
    loaded, loaded_messages = Session.load(session.id, sessions_dir=sessions_dir)
    assert loaded.acp_session_id is not None and loaded.acp_session_id.startswith("fake-session-")
    assert loaded_messages[-1]["content"] == view.final_text


async def test_run_interactive_turn_permission_post_tool_reply(tmp_path: Path) -> None:
    rt, _session, _dir, manager = _runtime(
        tmp_path, "permission", "run the tests", mode="auto", permission_policy={"execute": True}
    )
    try:
        view = ChannelTurnView()
        outcome = await run_interactive_turn(rt, view, loop_fn=make_direct_loop(manager))
    finally:
        await manager.aclose()
    assert outcome.status is TurnStatus.OK
    assert "echo: run the tests" in view.final_text


async def test_run_interactive_turn_abort_persists_marker_and_binding(tmp_path: Path) -> None:
    rt, session, sessions_dir, manager = _runtime(tmp_path, "long", "count slowly")
    abort = asyncio.Event()
    try:
        view = ChannelTurnView()
        task = asyncio.create_task(run_interactive_turn(rt, view, loop_fn=make_direct_loop(manager), abort_event=abort))
        await asyncio.sleep(0.6)
        abort.set()
        outcome = await asyncio.wait_for(task, timeout=15)
    finally:
        await manager.aclose()
    assert outcome.status is TurnStatus.ABORTED
    loaded, loaded_messages = Session.load(session.id, sessions_dir=sessions_dir)
    assert loaded.acp_session_id is not None
    assert loaded_messages[-1]["content"] == "[aborted by user]"


async def test_client_is_alive_false_when_reader_task_done(tmp_path: Path) -> None:
    client = AgyAcpClient([sys.executable, str(FAKE), "--fake-behavior=echo"], cwd=str(tmp_path))
    await client.start()
    try:
        assert client.is_alive is True
        assert client._reader_task is not None
        client._reader_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await client._reader_task
        assert client._proc is not None and client._proc.returncode is None
        assert client.is_alive is False
    finally:
        await client.close()


async def test_cached_session_preserves_model_and_handles_empty_modes(tmp_path: Path) -> None:
    async with _running(tmp_path, "echo", mode="auto") as manager:
        client = await manager._ensure_client()
        # Simulate an agent that reports current_model_id without config_options or available_modes.
        fake_res = SessionResult(session_id="s-minimal", current_model_id="vendor-model", modes=(), config_options=())
        effective, warnings, _opts = await manager._apply_settings(client, fake_res, SessionSettings(mode="auto"))
        assert effective.model == "vendor-model"
        assert effective.mode == "auto"
        assert warnings == ()

        handle = AcpSessionHandle(
            key="minimal",
            session_id="s-minimal",
            cwd=str(tmp_path),
            model="vendor-model",
            mode="auto",
            config_options=(),
            available_modes=(),
            client_ref=client,
        )
        manager._sessions["minimal"] = handle
        manager._by_session_id["s-minimal"] = handle
        # Re-ensuring with default config (model=None) must not wipe cached handle.model.
        second = await manager.ensure_session("minimal")
        assert second is handle
        assert second.model == "vendor-model"


async def test_atomic_run_turn_persists_recovered_session_id(tmp_path: Path) -> None:
    rt, session, sessions_dir, manager = _runtime(tmp_path, "echo", "recover me")
    session.set_acp_binding(session_id="missing-session", cwd=str(tmp_path), model="fake-base")
    try:
        view = ChannelTurnView()
        outcome = await run_interactive_turn(rt, view, loop_fn=make_direct_loop(manager))
    finally:
        await manager.aclose()
    assert outcome.status is TurnStatus.OK
    loaded, _ = Session.load(session.id, sessions_dir=sessions_dir)
    assert loaded.acp_session_id is not None
    assert loaded.acp_session_id != "missing-session"
    assert loaded.acp_session_id.startswith("fake-session-")


async def test_idle_eviction_waits_for_active_lease(tmp_path: Path) -> None:
    async with _running(tmp_path, "echo", idle_process_timeout_s=0.15) as manager:
        await manager.ensure_session("t1")
        async with manager._client_lease():
            await asyncio.sleep(0.3)
            # Active lease must block idle eviction.
            assert manager._client is not None and manager._client.is_alive
        # Once lease ends, eviction fires promptly (~0.15s).
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and manager._client is not None:
            await asyncio.sleep(0.05)
        assert manager._client is None


async def test_permission_selects_opaque_allow_once_kind_and_logs_denials(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async with _running(tmp_path, "permission-opaque", mode="auto") as manager:
        handle = await manager.ensure_session("t1")
        result = await manager.prompt(handle, _blocks("run tests"))
    assert result.tool_calls[0].status == "completed"

    manager = _manager(tmp_path, "echo", mode="accept-edits")
    req = PermissionRequest(
        session_id="s-1",
        tool_call_id="tc-1",
        title="rm -rf /tmp/x",
        kind="execute",
        options=(PermissionOption(option_id="opt-1", kind="allow_once", name="Allow"),),
    )
    with caplog.at_level("WARNING", logger="quartz.acp.manager"):
        decision = manager._decide_permission(req)
    assert decision.outcome == "cancelled"
    assert any("mode_disallowed" in rec.message and "execute" in rec.message for rec in caplog.records)


def test_channel_turn_view_whitespace_post_tool_uses_show_final() -> None:
    view = ChannelTurnView()
    view.on_text_delta("Let me check...")
    view.on_tool_call("t1", "read_file")
    view.on_text_delta("\n   \n")
    assert view.streamed_any[0] is False
    view.show_final("Completed 1 tool call(s); last: read_file")
    assert view.final_text == "Completed 1 tool call(s); last: read_file"
