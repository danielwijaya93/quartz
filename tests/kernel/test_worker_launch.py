"""Tests for background subagent detection and worker launch command building."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from quartz.kernel.host_bash import (
    HostBashManager,
    build_launch_worker_command,
    is_worker_command,
)


def _make_manager(tmp_path: Path) -> HostBashManager:
    return HostBashManager(
        cwd=tmp_path,
        spawn_spec=lambda _cmd: (None, {}),
        on_bg_update=lambda _n, _jobs: None,
        on_event=lambda _ev: None,
    )


def test_is_worker_command_detection() -> None:
    assert is_worker_command('quartz -p "fix tests" --cwd .') is True
    assert is_worker_command('/venv/bin/python -m quartz -p "hi" --cwd .') is True
    assert is_worker_command("cd /repo && python3 -m quartz --prompt 'go'") is True
    assert is_worker_command("pytest -q tests/") is False
    assert is_worker_command("echo quartz") is False


def test_build_launch_worker_command() -> None:
    cmd = build_launch_worker_command(
        "/tmp/prompt.md",
        "/repo",
        "sess-123",
        provider="openai",
        model="gpt-5",
        effort="high",
    )
    assert "-m quartz -p" in cmd
    assert "-r sess-123 --fork --cwd /repo" in cmd
    assert "--provider openai" in cmd
    assert "--model gpt-5" in cmd
    assert "--effort high" in cmd
    assert "--steer-file" not in cmd


def test_build_launch_worker_command_requires_session_id() -> None:
    with pytest.raises(ValueError, match="session_id"):
        build_launch_worker_command("/tmp/prompt.md", "/repo", "")


def test_launch_worker_refused_in_headless(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path)
    mgr.configure(headless=True)
    with pytest.raises(RuntimeError, match="headless"):
        mgr.start_launch_worker(prompt_file="/tmp/prompt.md", cwd=str(tmp_path), session_id="sess-123")


@pytest.mark.asyncio
async def test_running_jobs_label_workers_as_subagents(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path)
    try:
        shell = mgr.start_bash(f"{sys.executable} -c 'import time; time.sleep(5)'")
        worker = mgr.start_bash(
            f"{sys.executable} -c 'import time; time.sleep(5)'",
            is_worker=True,
        )
        jobs = {j["pid"]: j for j in mgr.running_jobs()}
        assert jobs[int(shell["pid"])]["kind"] == "bash"
        assert jobs[int(worker["pid"])]["kind"] == "subagent"
        assert "steerable" not in jobs[int(worker["pid"])]
    finally:
        await mgr.akill_job(int(shell["pid"]), grace=0.2)
        await mgr.akill_job(int(worker["pid"]), grace=0.2)
        mgr.close_all()
