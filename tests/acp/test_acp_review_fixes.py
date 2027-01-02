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


def test_summary_text_bounds_huge_json_without_full_dump() -> None:
    from quartz.acp.manager import _summary_text

    huge = {"items": ["x" * 100 for _ in range(50_000)]}
    summary = _summary_text({"rawOutput": huge})
    assert len(summary) == 300
    assert summary.startswith('{"items":["xxxx')


@pytest.mark.asyncio
async def test_run_turn_cleans_session_lock_when_ensure_session_fails(tmp_path: Path) -> None:
    from quartz.acp.client import AcpClientError
    from quartz.acp.manager import AgyManager

    mgr = AgyManager(cwd=tmp_path)

    async def _boom(*_a: object, **_kw: object) -> object:
        raise AcpClientError("spawn failed")

    mgr._ensure_session_locked = _boom  # type: ignore[method-assign]
    with pytest.raises(AcpClientError, match="spawn failed"):
        await mgr.run_turn("ephemeral-key", [{"type": "text", "text": "hi"}])
    assert "ephemeral-key" not in mgr._session_locks
    assert "ephemeral-key" not in mgr._session_lock_refs
    await mgr.aclose()


@pytest.mark.asyncio
async def test_acp_client_send_obj_uses_compact_json_separators() -> None:
    from quartz.acp.client import AgyAcpClient

    sent: list[bytes] = []

    class _FakeStdin:
        def write(self, data: bytes) -> None:
            sent.append(data)

        async def drain(self) -> None:
            pass

    class _FakeProc:
        stdin = _FakeStdin()

    client = AgyAcpClient(["noop"])
    client._proc = _FakeProc()  # type: ignore[assignment]
    await client._send_obj({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"a": 1, "b": 2}})
    assert sent == [b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"a":1,"b":2}}\n']
