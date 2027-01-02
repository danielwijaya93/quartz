"""Tests for pidfd-based detached job watching and lightweight running_count()."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from quartz.kernel.detached_jobs import DetachedJobRegistry
from quartz.kernel.detached_watcher import watch_detached_job
from quartz.kernel.host_bash import HostBashManager


@pytest.mark.asyncio
async def test_detached_watcher_wakes_promptly_on_exit(tmp_path: Path) -> None:
    """On Linux with pidfd_open, watch_detached_job wakes well under 100 ms after exit."""
    proc = await asyncio.to_thread(subprocess.Popen, [sys.executable, "-c", "import time; time.sleep(0.08)"])
    meta = {"pid": proc.pid, "command": "sleep 0.08", "started_at": time.time()}
    events: list[tuple[dict[str, object], float]] = []
    exit_ts: list[float] = []

    async def _track_exit() -> None:
        await asyncio.to_thread(proc.wait)
        exit_ts.append(time.monotonic())

    exit_task = asyncio.create_task(_track_exit())
    await watch_detached_job(tmp_path, meta, on_event=lambda ev: events.append((ev, time.monotonic())))
    await exit_task

    assert len(events) == 1
    ev, seen_ts = events[0]
    assert ev["event"] == "bash_done"
    assert ev["pid"] == proc.pid
    assert ev["detached"] is True
    if sys.platform == "linux":
        latency_ms = (seen_ts - exit_ts[0]) * 1000
        assert latency_ms < 100.0, f"detached watcher took {latency_ms:.1f} ms after exit"


def test_running_count_skips_dict_materialization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(tmp_path))
    running_dir = tmp_path / "job-run"
    running_dir.mkdir()
    (running_dir / "meta.json").write_text(
        json.dumps({"id": "job-run", "pid": os.getpid(), "command": "alive", "session_id": "s1"}),
        encoding="utf-8",
    )
    done_dir = tmp_path / "job-done"
    done_dir.mkdir()
    (done_dir / "meta.json").write_text(
        json.dumps({"id": "job-done", "pid": os.getpid(), "command": "done", "session_id": "s1"}),
        encoding="utf-8",
    )
    (done_dir / "result.json").write_text(json.dumps({"exit_code": 0, "duration": 0.1}), encoding="utf-8")

    bm = HostBashManager(
        cwd=tmp_path,
        spawn_spec=lambda _cmd: (None, {}),
        on_event=lambda _ev: None,
        session_id="s1",
        adopt_detached=False,
    )
    bm._detached.running_entries = MagicMock(side_effect=AssertionError("running_entries must not be called"))  # type: ignore[method-assign]
    assert bm.running_count() == 1
    assert DetachedJobRegistry(lambda _cmd: (None, {})).running_count(session_id="s2") == 0
