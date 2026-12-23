"""Tests for per-session scratch directories, `/scratch`, kernel plumbing, and MCP reload."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from quartz.core.commands import COMMAND_REGISTRY, CommandResult
from quartz.core.commands.session_cmds import switch_session
from quartz.core.loop import TurnUsage
from quartz.core.prompt import build_system_prompt
from quartz.core.runtime import AgentRuntime
from quartz.core.scratch import (
    SCRATCH_DIR_ENV,
    SCRATCH_ROOT_ENV,
    clear_scratch_dir,
    scratch_root,
    scratch_stats,
    session_scratch_dir,
)
from quartz.core.session import Session
from quartz.kernel.client import KernelClient
from quartz.kernel.helpers import scratch
from quartz.kernel.host_rpc import HostRpcHandler


def test_scratch_root_and_session_dir_lazy_and_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom_root = tmp_path / "custom-scratch"
    monkeypatch.setenv(SCRATCH_ROOT_ENV, str(custom_root))

    assert scratch_root() == custom_root.resolve()

    sdir = session_scratch_dir("sess-123", create=False)
    assert sdir == (custom_root / "sess-123").resolve()
    assert not sdir.exists()

    sdir_created = session_scratch_dir("sess-123", create=True)
    assert sdir_created == sdir
    assert sdir.is_dir()

    with pytest.raises(ValueError):
        session_scratch_dir("../escape")
    with pytest.raises(ValueError):
        session_scratch_dir("a/b")


def test_scratch_helper_uses_env_var_and_creates_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "session-abc"
    monkeypatch.setenv(SCRATCH_DIR_ENV, str(target))
    assert not target.exists()

    resolved = scratch()
    assert resolved == target.resolve()
    assert target.is_dir()


def test_prompt_includes_scratch_dir_and_helper(tmp_path: Path) -> None:
    sdir = (tmp_path / "scratch" / "s1").resolve()
    prompt = build_system_prompt(tmp_path, scratch_dir=sdir)
    assert f"Scratch: `{sdir}`" in prompt
    assert "`scratch()`" in prompt


@pytest.mark.asyncio
async def test_kernel_exec_cell_receives_quartz_scratch_dir(tmp_path: Path) -> None:
    sdir = (tmp_path / "scratch-cell").resolve()
    kernel = KernelClient(cwd=tmp_path, prewarm=False, host_mcp=False)
    await kernel.astart()
    try:
        kernel.configure(scratch_dir=sdir)
        res = await kernel.exec_cell('p = scratch() / "probe.txt"\nwrite(p, "hello scratch")\nprint(p.read_text())')
        assert res.ok, res.stderr
        assert "hello scratch" in res.stdout
        assert (sdir / "probe.txt").read_text() == "hello scratch"
    finally:
        await kernel.aclose()


class _DummyKernel:
    def __init__(self, cwd: Path) -> None:
        self.cwd = cwd
        self.scratch_dirs: list[Path | None] = []
        self.restarted = 0

    def configure(self, *, headless: bool | None = None, scratch_dir: Path | None = None) -> None:
        del headless
        self.scratch_dirs.append(scratch_dir)

    def restart(self) -> None:
        self.restarted += 1

    def list_helpers(self, timeout: float = 5.0) -> dict[str, Any]:
        del timeout
        return {"helpers": [], "warnings": []}


def _make_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[AgentRuntime, _DummyKernel]:
    monkeypatch.setenv(SCRATCH_ROOT_ENV, str(tmp_path / "scratch-root"))
    sessions_dir = tmp_path / "sessions"
    sess = Session.create(tmp_path, sessions_dir=sessions_dir)
    kernel = _DummyKernel(tmp_path)
    rt = AgentRuntime(
        cwd=tmp_path,
        kernel=kernel,  # type: ignore[arg-type]
        client=object(),  # type: ignore[arg-type]
        provider_name="test",
        model="test-model",
        effort="medium",
        system_prompt=build_system_prompt(tmp_path, scratch_dir=session_scratch_dir(sess.id)),
        active_session=sess,
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=100_000,
        compact_reserve_tokens=8_000,
        keep_recent_tokens=16_000,
    )
    return rt, kernel


def test_cmd_scratch_list_and_clear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, _ = _make_runtime(tmp_path, monkeypatch)
    cmd = COMMAND_REGISTRY.get("/scratch")
    assert cmd is not None and cmd.handler is not None and cmd.immediate is True

    res_empty = cmd.handler(rt, "")
    assert isinstance(res_empty, CommandResult)
    assert res_empty.kind == "text"
    assert "0 files" in res_empty.body
    assert "created on first use" in res_empty.body

    sdir = rt.scratch_dir
    assert sdir is not None
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "a.py").write_text("print(1)\n", encoding="utf-8")
    (sdir / "sub").mkdir()
    (sdir / "sub" / "b.txt").write_text("data", encoding="utf-8")

    files, size = scratch_stats(sdir)
    assert files == 2 and size > 0

    res_pop = cmd.handler(rt, "")
    assert isinstance(res_pop, CommandResult)
    assert "2 files" in res_pop.body
    assert str(sdir) in res_pop.body

    res_clear = cmd.handler(rt, "clear")
    assert isinstance(res_clear, CommandResult)
    assert "Cleared 2 entries" in res_clear.body
    assert scratch_stats(sdir) == (0, 0)
    assert clear_scratch_dir(sdir) == 0


def test_reset_and_switch_session_rebind_scratch_and_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, kernel = _make_runtime(tmp_path, monkeypatch)
    old_id = rt.active_session.id
    old_sdir = session_scratch_dir(old_id)
    assert str(old_sdir) in rt.system_prompt

    reset_cmd = COMMAND_REGISTRY.get("/reset")
    assert reset_cmd is not None and reset_cmd.handler is not None
    res = reset_cmd.handler(rt, "")
    if asyncio.iscoroutine(res):
        asyncio.run(res)

    new_id = rt.active_session.id
    assert new_id != old_id
    new_sdir = session_scratch_dir(new_id)
    assert kernel.scratch_dirs[-1] == new_sdir
    assert str(new_sdir) in rt.system_prompt
    assert str(old_sdir) not in rt.system_prompt

    # Switching back to the original session rebinds both kernel and prompt.
    monkeypatch.setattr(
        Session,
        "load",
        classmethod(
            lambda cls, sid, sessions_dir=None: (
                Session.create(tmp_path, sessions_dir=sessions_dir or (tmp_path / "sessions")),
                [],
            )
        ),
    )
    switched = asyncio.run(switch_session(rt, old_id))
    switched_sdir = session_scratch_dir(switched.id)
    assert kernel.scratch_dirs[-1] == switched_sdir
    assert str(switched_sdir) in rt.system_prompt


@pytest.mark.asyncio
async def test_host_rpc_reload_mcp_preserves_inflight_tasks(tmp_path: Path) -> None:
    handler = HostRpcHandler(cwd=tmp_path)
    closed = asyncio.Event()
    inflight_done = asyncio.Event()

    class _FakeMgr:
        async def close(self) -> None:
            closed.set()

    handler._host_mcp = _FakeMgr()

    async def _slow_rpc() -> None:
        await inflight_done.wait()

    loop = asyncio.get_running_loop()
    task = loop.create_task(_slow_rpc())
    handler._inflight["req-1"] = (loop, task)

    handler.reload_mcp()
    assert handler._host_mcp is None
    assert not task.cancelled()
    await asyncio.sleep(0)
    assert not closed.is_set(), "must wait for in-flight RPC before closing old manager"

    inflight_done.set()
    await task
    await asyncio.wait_for(closed.wait(), timeout=2.0)
