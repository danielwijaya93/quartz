"""Manager tests against the fake ACP server fixture (no network, no quota)."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from quartz.acp.config import acp_config_from_dict
from quartz.acp.manager import AgyManager
from quartz.acp.types import AcpConfig, PermissionPolicy, SessionSettings

FAKE = Path(__file__).parent / "fake_agy.py"


def _manager(tmp_path: Path, behavior: str = "echo", **overrides: object) -> AgyManager:
    raw = {"command": "unused-by-tests", **overrides}
    config = acp_config_from_dict(raw)
    return AgyManager(
        tmp_path,
        config,
        command_argv=(sys.executable, str(FAKE), f"--fake-behavior={behavior}"),
    )


@contextlib.asynccontextmanager
async def _running(tmp_path: Path, behavior: str = "echo", **overrides: object) -> AsyncIterator[AgyManager]:
    manager = _manager(tmp_path, behavior, **overrides)
    try:
        yield manager
    finally:
        await manager.aclose()


def _blocks(text: str) -> list[dict[str, object]]:
    return [{"type": "text", "text": text}]


async def test_echo_prompt_roundtrip(tmp_path: Path) -> None:
    async with _running(tmp_path) as manager:
        handle = await manager.ensure_session("thread-1", settings=SessionSettings(mode="plan", thought_level="low"))
        result = await manager.prompt(handle, _blocks("hello world"))
    assert result.stop_reason == "end_turn"
    assert "echo: hello world" in result.text
    assert result.session_id.startswith("fake-session-")
    assert handle.thought_level == "low"


async def test_thought_level_downgraded_when_unavailable(tmp_path: Path) -> None:
    async with _running(tmp_path) as manager:
        handle = await manager.ensure_session(
            "thread-1", settings=SessionSettings(model="fake-alt", thought_level="xhigh", mode="auto")
        )
    assert handle.model == "fake-alt"
    assert handle.thought_level == "high"
    assert any("thought level" in w for w in handle.warnings)


async def test_resume_after_restart_reapplies_pins(tmp_path: Path) -> None:
    settings = SessionSettings(thought_level="low", mode="plan")
    async with _running(tmp_path) as manager:
        first = await manager.ensure_session("thread-1", settings=settings)
        sid = first.session_id
        await manager._close_client(clear_sessions=True)
        resumed = await manager.ensure_session("thread-1", settings=settings, resume_session_id=sid)
        assert resumed.session_id == sid
        assert resumed.thought_level == "low"
        assert resumed.mode == "plan"
        result = await manager.prompt(resumed, _blocks("again"))
    assert "echo: again" in result.text


async def test_permission_denied_for_execute_in_accept_edits(tmp_path: Path) -> None:
    async with _running(tmp_path, "permission") as manager:
        handle = await manager.ensure_session("thread-1", settings=SessionSettings(mode="accept-edits"))
        result = await manager.prompt(handle, _blocks("run tests"))
    assert result.tool_calls[0].kind == "execute"
    assert result.tool_calls[0].status == "failed"


async def test_permission_allowed_for_execute_in_auto(tmp_path: Path) -> None:
    async with _running(tmp_path, "permission", permission_policy={"execute": True}) as manager:
        handle = await manager.ensure_session("thread-1", settings=SessionSettings(mode="auto"))
        result = await manager.prompt(handle, _blocks("run tests"))
    assert result.tool_calls[0].status == "completed"


async def test_policy_matrix(tmp_path: Path) -> None:
    manager = AgyManager(tmp_path, AcpConfig(permission_policy=PermissionPolicy()))
    assert manager._policy_allows("read", "plan") is True
    assert manager._policy_allows("search", "default") is True
    assert manager._policy_allows("edit", "plan") is False
    assert manager._policy_allows("edit", "accept-edits") is True
    assert manager._policy_allows("delete", "accept-edits") is True
    assert manager._policy_allows("move", "accept-edits") is True
    assert manager._policy_allows("delete", "plan") is False
    assert manager._policy_allows("execute", "auto") is True
    assert manager._policy_allows("other", "auto") is True
    assert manager._policy_allows("other", "accept-edits") is False
    assert manager._policy_allows("unknown-kind", "auto") is False
    permissive = AgyManager(tmp_path, AcpConfig(permission_policy=PermissionPolicy(execute=True)))
    assert permissive._policy_allows("execute", "auto") is True
    assert permissive._policy_allows("execute", "accept-edits") is False


async def test_oversized_notification_survives(tmp_path: Path) -> None:
    async with _running(tmp_path, "big") as manager:
        handle = await manager.ensure_session("thread-1")
        result = await manager.prompt(handle, _blocks("big incoming"))
    assert "echo: big incoming" in result.text


async def test_abort_event_cancels_long_prompt(tmp_path: Path) -> None:
    async with _running(tmp_path, "long") as manager:
        handle = await manager.ensure_session("thread-1")
        abort = asyncio.Event()

        async def _abort_soon() -> None:
            await asyncio.sleep(0.5)
            abort.set()

        aborter = asyncio.create_task(_abort_soon())
        started = time.monotonic()
        result = await manager.prompt(handle, _blocks("count slowly"), abort_event=abort)
        aborter.cancel()
    assert result.stop_reason == "cancelled"
    assert time.monotonic() - started < 10


async def test_external_cancel_releases_prompt_lock(tmp_path: Path) -> None:
    async with _running(tmp_path, "long") as manager:
        handle = await manager.ensure_session("thread-1")
        task = asyncio.create_task(manager.prompt(handle, _blocks("count slowly")))
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        assert not manager.session_lock("thread-1").locked()


async def test_doctor_report(tmp_path: Path) -> None:
    async with _running(tmp_path) as manager:
        report = await manager.doctor()
    assert report.found is True
    assert report.agent_name == "Fake ACP Server"
    assert "fake-base" in report.models
    assert report.thought_levels == ("low", "high")
    assert report.error is None


async def test_suffixed_model_name_resolves_to_base_model_without_warning(tmp_path: Path) -> None:
    async with _running(tmp_path, model="fake-alt-low") as manager:
        handle = await manager.ensure_session("thread-suffix")
    assert handle.model == "fake-alt"
    assert handle.thought_level == "low"
    assert handle.warnings == ()


async def test_idle_process_eviction_and_respawn(tmp_path: Path) -> None:
    async with _running(tmp_path, "echo", idle_process_timeout_s=0.3) as manager:
        handle = await manager.ensure_session("thread-1")
        sid = handle.session_id
        await manager.prompt(handle, _blocks("first"))
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline and manager._client is not None:
            await asyncio.sleep(0.05)
        assert manager._client is None
        resumed = await manager.ensure_session("thread-1", resume_session_id=sid)
        result = await manager.prompt(resumed, _blocks("second"))
    assert "echo: second" in result.text


async def test_config_mode_applies_to_cached_session(tmp_path: Path) -> None:
    async with _running(tmp_path, "echo", mode="auto") as manager:
        first = await manager.ensure_session("t1", settings=SessionSettings(mode="accept-edits"))
        assert first.mode == "accept-edits"
        second = await manager.ensure_session("t1")
    assert second.session_id == first.session_id
    assert second.mode == "auto"


async def test_concurrent_prompts_on_different_sessions_run_in_parallel(tmp_path: Path) -> None:
    async with _running(tmp_path, "echo") as manager:
        h1 = await manager.ensure_session("thread-a")
        h2 = await manager.ensure_session("thread-b")
        client = await manager._ensure_client()

        active = 0
        max_active = 0

        orig_prompt = client.prompt

        async def _slow_prompt(session_id, blocks, **kwargs):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.15)
                return await orig_prompt(session_id, blocks, **kwargs)
            finally:
                active -= 1

        client.prompt = _slow_prompt  # type: ignore[method-assign]
        res1, res2 = await asyncio.gather(
            manager.prompt(h1, _blocks("from a")),
            manager.prompt(h2, _blocks("from b")),
        )
    assert max_active == 2
    assert "echo: from a" in res1.text
    assert "echo: from b" in res2.text
