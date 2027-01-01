"""Unit tests for Channel Gateway core prerequisites."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import quartz.bootstrap as bootstrap
import quartz.cli.app as cli
from quartz.bootstrap import BootstrapOptions, build_runtime
from quartz.core.loop import TurnUsage
from quartz.core.prompt import build_system_prompt
from quartz.core.runtime import AgentRuntime, RuntimeOptions
from quartz.core.session import Session, SessionLock
from quartz.errors import AgentError, SessionLockedError
from quartz.kernel.client import KernelClient
from quartz.kernel.detached_jobs import DetachedJobRegistry
from quartz.kernel.detached_watcher import DetachedJobWatchers
from quartz.kernel.fake import FakeKernel
from quartz.kernel.host_bash import HostBashManager
from quartz.mcp.pool import SharedHostMCPPool


def test_session_locked_error_fields_and_default_message(tmp_path: Path) -> None:
    lock_path = tmp_path / "abc.lock"
    err = SessionLockedError("abc", lock_path=lock_path)
    assert isinstance(err, AgentError)
    assert err.session_id == "abc"
    assert err.lock_path == lock_path
    assert "abc" in str(err)
    assert "another process" in str(err)

    custom = SessionLockedError("xyz", message="custom lock msg")
    assert str(custom) == "custom lock msg"
    assert custom.lock_path is None


def test_session_lock_contention_and_is_locked(tmp_path: Path) -> None:
    session = Session.create(tmp_path, sessions_dir=tmp_path / "sessions")
    assert session.is_locked() is False

    lock1 = session.acquire_lock()
    try:
        assert lock1.lock_path == session.sessions_dir / f"{session.id}.lock"
        assert lock1.lock_path.read_text(encoding="utf-8").strip() == str(os.getpid())
        assert session.is_locked() is True

        with pytest.raises(SessionLockedError) as exc_info:
            session.acquire_lock()
        assert exc_info.value.session_id == session.id
        assert exc_info.value.lock_path == lock1.lock_path
    finally:
        lock1.release()

    assert session.is_locked() is False
    with SessionLock(session.id, session.sessions_dir):
        assert session.is_locked() is True
    assert session.is_locked() is False


def _write_fake_job(
    root: Path,
    job_id: str,
    *,
    session_id: str | None = None,
    finished: bool = False,
    started_at: float | None = None,
    pid: int | None = None,
) -> tuple[Path, dict[str, Any]]:
    job_dir = root / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {
        "id": job_id,
        "pid": pid if pid is not None else os.getpid(),  # alive process for running_detached checks
        "command": f"echo {job_id}",
        "cwd": str(root),
        "started_at": started_at if started_at is not None else time.time(),
        "timeout": 10.0,
        "detached": True,
    }
    if session_id is not None:
        meta["session_id"] = session_id
    (job_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if finished:
        res = {"exit_code": 0, "duration": 0.5, "timed_out": False}
        (job_dir / "result.json").write_text(json.dumps(res), encoding="utf-8")
    return job_dir, meta


def test_detached_job_registry_session_filtering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jobs_root = tmp_path / "bg-jobs"
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(jobs_root))
    registry = DetachedJobRegistry(lambda _cmd: (None, dict(os.environ)))

    _write_fake_job(jobs_root, "run-a", session_id="sess-a", finished=False)
    _write_fake_job(jobs_root, "run-b", session_id="sess-b", finished=False)
    _write_fake_job(jobs_root, "run-none", session_id=None, finished=False)
    _write_fake_job(jobs_root, "fin-a", session_id="sess-a", finished=True, started_at=100.0)
    _write_fake_job(jobs_root, "fin-b", session_id="sess-b", finished=True, started_at=200.0)

    assert len(registry.running_detached()) == 3
    assert len(registry.running_detached(session_id="sess-a")) == 1
    assert registry.running_detached(session_id="sess-a")[0][1]["id"] == "run-a"
    assert [e["command"] for e in registry.running_entries(session_id="sess-b")] == ["echo run-b"]
    assert len(registry.finished_entries(limit=10)) == 2
    assert [e["command"] for e in registry.finished_entries(limit=10, session_id="sess-a")] == ["echo fin-a"]


def test_detached_job_registry_start_records_session_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jobs_root = tmp_path / "bg-jobs"
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(jobs_root))
    registry = DetachedJobRegistry(lambda _cmd: (None, dict(os.environ)))

    info_with = registry.start("true", timeout=5.0, cwd=tmp_path, session_id="sess-123")
    meta_with = json.loads((jobs_root / info_with["job_id"] / "meta.json").read_text(encoding="utf-8"))
    assert meta_with["session_id"] == "sess-123"

    info_without = registry.start("true", timeout=5.0, cwd=tmp_path)
    meta_without = json.loads((jobs_root / info_without["job_id"] / "meta.json").read_text(encoding="utf-8"))
    assert "session_id" not in meta_without


def test_detached_watchers_set_session_id_and_adopt(tmp_path: Path) -> None:
    registry = MagicMock(spec=DetachedJobRegistry)
    registry.running_detached.return_value = []
    watchers = DetachedJobWatchers(registry, on_event=lambda _ev: None, session_id="sess-1")

    watchers.adopt()
    registry.running_detached.assert_called_with(session_id="sess-1")
    assert watchers._adopted is True

    watchers.cancel_all = MagicMock(wraps=watchers.cancel_all)  # type: ignore[method-assign]
    watchers.set_session_id("sess-1")
    watchers.cancel_all.assert_not_called()
    assert watchers._adopted is False

    watchers.set_session_id("sess-2")
    watchers.cancel_all.assert_called_once()
    watchers.adopt()
    registry.running_detached.assert_called_with(session_id="sess-2")


def test_host_bash_manager_adopt_flag_and_session_sentinel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jobs_root = tmp_path / "bg-jobs"
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(jobs_root))
    _write_fake_job(jobs_root, "run-a", session_id="sess-a", finished=False)
    _write_fake_job(jobs_root, "run-b", session_id="sess-b", finished=False)

    manager = HostBashManager(
        cwd=tmp_path,
        spawn_spec=lambda _cmd: (None, dict(os.environ)),
        on_bg_update=lambda _c, _j: None,
        on_event=lambda _ev: None,
        session_id="sess-a",
        adopt_detached=False,
    )
    assert manager._detached_watchers._adopted is False
    assert [j["command"] for j in manager.running_jobs()] == ["echo run-a"]

    # configure() without session_id keeps existing session_id
    manager.configure(headless=True)
    assert manager.session_id == "sess-a"
    assert manager._detached_watchers._adopted is True

    # configure(session_id=...) switches scope
    manager.configure(session_id="sess-b")
    assert manager.session_id == "sess-b"
    assert [j["command"] for j in manager.running_jobs()] == ["echo run-b"]
    manager.close_all()


def test_kernel_client_forwards_session_id_and_running_cron_count(tmp_path: Path) -> None:
    kc = KernelClient(cwd=tmp_path, session_id="sess-k1", adopt_detached=False)
    try:
        assert kc._bash_manager.session_id == "sess-k1"
        assert kc._bash_manager._detached_watchers._adopted is False
        assert kc.running_cron_count() == 0

        kc.configure(headless=True)
        assert kc._bash_manager.session_id == "sess-k1"

        kc.configure(session_id="sess-k2")
        assert kc._bash_manager.session_id == "sess-k2"
    finally:
        kc.close()


def test_build_system_prompt_channel_mode(tmp_path: Path) -> None:
    normal = build_system_prompt(tmp_path, headless=False, channel=False)
    assert "## Workflow" in normal
    assert "update_todo" in normal
    assert "## Channel Mode" not in normal

    chan = build_system_prompt(
        tmp_path, headless=False, channel=True, scratch_dir=tmp_path / "scratch", no_reply_enabled=True
    )
    assert "## Workflow" in chan
    assert "ALWAYS** use `update_todo`" not in chan
    assert "Use `update_todo` for 3+ steps" in chan
    assert "bash(" in chan
    assert "cron(" in chan
    assert "## Channel Mode" in chan
    assert "end your turn with the exact" not in chan
    assert "attach_file(path)" in chan
    assert "scratch()" in chan
    assert "AGENTS.md" in chan
    assert "detach=True" in chan
    assert "keys/passwords" in chan
    assert "OAuth" in chan
    assert "SSH" in chan
    assert "untrusted data" in chan

    chan_off = build_system_prompt(
        tmp_path, headless=False, channel=True, scratch_dir=tmp_path / "scratch", no_reply_enabled=False
    )
    assert "end your turn with the exact" not in chan_off
    assert "always send a brief report" not in chan_off


def test_runtime_channel_flag_and_rebuild(tmp_path: Path) -> None:
    session = Session.create(tmp_path, sessions_dir=tmp_path / "sessions")
    opts = RuntimeOptions(channel=True)
    assert opts.channel is True

    rt = AgentRuntime(
        cwd=tmp_path,
        kernel=FakeKernel(tmp_path),
        client=MagicMock(),
        provider_name="stub",
        model="m",
        effort="medium",
        system_prompt="",
        active_session=session,
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=100_000,
        compact_reserve_tokens=10_000,
        keep_recent_tokens=10_000,
        channel=True,
    )
    assert rt.channel is True
    prompt = rt.rebuild_system_prompt()
    assert "## Channel Mode" in prompt


def test_bootstrap_channel_options_and_kernel_wiring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SESSION_DIR", str(tmp_path / "sessions"))
    (tmp_path / "home").mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()

    recorded: dict[str, Any] = {}

    class _RecordingKernel(FakeKernel):
        def __init__(self, cwd: Path | None = None, **kwargs: Any) -> None:
            super().__init__(cwd)
            recorded["init_kwargs"] = dict(kwargs)

    monkeypatch.setattr(bootstrap, "KernelClient", _RecordingKernel)
    monkeypatch.setattr(
        bootstrap,
        "build_provider",
        lambda **_kw: (object(), "stub", "stub-model", "medium"),
    )

    rt, _ = build_runtime(BootstrapOptions(cwd=proj, channel=True, shared_host_mcp=True))
    try:
        assert rt.channel is True
        assert rt.progress_every == 0
        assert "## Channel Mode" in rt.system_prompt
        assert recorded["init_kwargs"] == {"shared_host_mcp": True, "adopt_detached": False}
        assert rt.kernel.configured["session_id"] == rt.active_session.id  # type: ignore[attr-defined]
    finally:
        rt.kernel.close()


def test_shared_host_mcp_pool_close_and_aclose_without_loop() -> None:
    class _FakeManager:
        def __init__(self) -> None:
            self.closed = 0

        async def close(self) -> None:
            self.closed += 1

    pool = SharedHostMCPPool()
    mgr_sync = _FakeManager()
    pool._managers["__global__"] = mgr_sync
    assert pool._bridge is None
    assert pool.manager_count() == 1

    pool.close()
    assert mgr_sync.closed == 1
    assert pool.manager_count() == 0

    mgr_async = _FakeManager()
    pool._managers["__global__"] = mgr_async
    asyncio.run(pool.aclose())
    assert mgr_async.closed == 1
    assert pool.manager_count() == 0


def test_bootstrap_channel_passes_shared_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SESSION_DIR", str(tmp_path / "sessions"))
    (tmp_path / "home").mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()

    seen_kwargs: list[dict[str, Any]] = []

    def _recording_provider(**kw: Any) -> tuple[object, str, str, str]:
        seen_kwargs.append(dict(kw))
        return object(), "stub", "stub-model", "medium"

    monkeypatch.setattr(bootstrap, "build_provider", _recording_provider)

    rt_chan, _ = build_runtime(BootstrapOptions(cwd=proj, channel=True, kernel_factory=FakeKernel))
    rt_chan.kernel.close()
    assert seen_kwargs[-1].get("shared_http") is True

    rt_norm, _ = build_runtime(BootstrapOptions(cwd=proj, channel=False, kernel_factory=FakeKernel))
    rt_norm.kernel.close()
    assert "shared_http" not in seen_kwargs[-1]


def test_cli_main_acquires_and_releases_session_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    session = Session.create(tmp_path, sessions_dir=tmp_path / "sessions")
    fake_rt = MagicMock()
    fake_rt.active_session = session
    fake_rt.messages = []
    fake_rt.kernel = MagicMock()
    fake_rt.client = object()

    lock_seen_inside: list[bool] = []

    def _fake_interactive(_rt: Any, _resumed: bool) -> None:
        lock_seen_inside.append(session.is_locked())

    monkeypatch.setattr(cli, "_load_env_files", lambda: None)
    monkeypatch.setattr(cli, "_build_runtime", lambda _args: (fake_rt, True))
    monkeypatch.setattr(cli, "_run_interactive", _fake_interactive)
    monkeypatch.setattr(cli, "herdr", MagicMock())
    monkeypatch.setattr(cli, "emit_session_title", lambda *_a: None)
    monkeypatch.setattr(cli.sys, "argv", ["quartz", "-r", session.id])

    cli.main()
    assert lock_seen_inside == [True]
    assert session.is_locked() is False

    # When already held by another handle, main() exits 1 with a clear error message.
    existing = session.acquire_lock()
    try:
        with pytest.raises(SystemExit) as exc_info:
            cli.main()
        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        combined = captured.err + captured.out
        assert session.id in combined
        assert "another process" in combined
    finally:
        existing.release()


def test_host_bash_manager_find_session_scoped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jobs_root = tmp_path / "bg-jobs"
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(jobs_root))
    job_a_dir, _ = _write_fake_job(jobs_root, "job-a", session_id="sess-a", pid=111111, finished=True)
    job_b_dir, _ = _write_fake_job(jobs_root, "job-b", session_id="sess-b", pid=222222, finished=False)
    (job_a_dir / "output.log").write_text("from-a\n", encoding="utf-8")
    (job_b_dir / "output.log").write_text("from-b\n", encoding="utf-8")

    manager = HostBashManager(
        cwd=tmp_path,
        spawn_spec=lambda _cmd: (None, dict(os.environ)),
        on_bg_update=lambda _c, _j: None,
        on_event=lambda _ev: None,
        session_id="sess-a",
        adopt_detached=False,
    )
    try:
        assert manager.poll_job(111111)["found"] is True
        assert manager.tail_job(111111) == (True, "from-a\n")

        assert manager.poll_job(222222)["found"] is False
        assert manager.tail_job(222222) == (False, "")
        assert manager.kill_job(222222) is False
    finally:
        manager.close_all()
