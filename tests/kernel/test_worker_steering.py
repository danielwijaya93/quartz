"""Tests for background subagent detection, steering inbox files, and headless polling."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from quartz.cli.app import _poll_steer_file
from quartz.kernel.host_bash import (
    HostBashManager,
    build_launch_worker_command,
    is_worker_command,
)


def _make_manager(tmp_path: Path) -> HostBashManager:
    return HostBashManager(
        cwd=tmp_path,
        spawn_spec=lambda _cmd: (None, {}, None),
        on_bg_update=lambda _n, _jobs: None,
        on_event=lambda _ev: None,
        bridge_enabled=lambda: False,
    )


def test_is_worker_command_detection() -> None:
    assert is_worker_command('quartz -p "fix tests" --cwd .') is True
    assert is_worker_command('/venv/bin/python -m quartz -p "hi" --cwd .') is True
    assert is_worker_command("cd /repo && python3 -m quartz --prompt 'go'") is True
    assert is_worker_command("pytest -q tests/") is False
    assert is_worker_command("echo quartz") is False


def test_build_launch_worker_command_includes_steer_file() -> None:
    cmd = build_launch_worker_command(
        "/tmp/prompt.md",
        "/repo",
        "sess-123",
        use_quartz_shim=True,
        steer_file="/tmp/steer-abc.jsonl",
    )
    assert "--steer-file /tmp/steer-abc.jsonl" in cmd


@pytest.mark.asyncio
async def test_host_bash_manager_steer_worker_and_errors(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path)
    try:
        # Plain shell job is not steerable
        shell_info = mgr.start_bash(f"{sys.executable} -c 'import time; time.sleep(5)'")
        shell_pid = int(shell_info["pid"])
        jobs = mgr.running_jobs()
        shell_job = next(j for j in jobs if j["pid"] == shell_pid)
        assert shell_job["kind"] == "bash"
        assert shell_job["steerable"] is False

        with pytest.raises(ValueError, match="does not support"):
            mgr.steer_job(shell_pid, "please stop")

        # Worker job created via is_worker=True gets a steer inbox
        worker_info = mgr.start_bash(
            f"{sys.executable} -c 'import time; time.sleep(5)'",
            is_worker=True,
        )
        worker_pid = int(worker_info["pid"])
        handle = mgr._running[worker_pid]
        steer_file = handle.steer_file
        assert steer_file is not None and steer_file.exists()

        res = mgr.steer_job(worker_pid, "Focus on unit tests first")
        assert res["queued"] is True
        assert res["steerCount"] == 1

        lines = steer_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        assert json.loads(lines[0])["text"] == "Focus on unit tests first"

        worker_job = next(j for j in mgr.running_jobs() if j["pid"] == worker_pid)
        assert worker_job["kind"] == "subagent"
        assert worker_job["steerable"] is True
        assert worker_job["steerCount"] == 1
        assert worker_job["lastSteer"] == "Focus on unit tests first"

        with pytest.raises(ValueError, match="cannot be empty"):
            mgr.steer_job(worker_pid, "   ")

        with pytest.raises(KeyError):
            mgr.steer_job(999999999, "hello")

        await mgr.akill_job(worker_pid, grace=0.2)
        await mgr.akill_job(shell_pid, grace=0.2)
        assert not steer_file.exists()
    finally:
        mgr.close_all()


@pytest.mark.asyncio
async def test_poll_steer_file_reads_complete_jsonl_lines(tmp_path: Path) -> None:
    steer_path = tmp_path / "steer.jsonl"
    queue: asyncio.Queue[str] = asyncio.Queue()
    task = asyncio.create_task(_poll_steer_file(steer_path, queue, poll_interval=0.02))
    try:
        # Partial write without newline should not be emitted yet
        with steer_path.open("w", encoding="utf-8") as fh:
            fh.write('{"text": "first')
        await asyncio.sleep(0.06)
        assert queue.empty()

        # Completing the line + adding a second line delivers both in order
        with steer_path.open("a", encoding="utf-8") as fh:
            fh.write(' note"}\n{"text": "second note"}\n')
        first = await asyncio.wait_for(queue.get(), timeout=1.0)
        second = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert first == "first note"
        assert second == "second note"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
