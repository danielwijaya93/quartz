"""Bounded inline waiting for jobs a cell started but never awaited.

A command that never exits (a server, a watcher) must not hold a cell open forever; the
handle has to come back to the model so it can poll in a later cell.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from quartz.kernel.bash_jobs import BashResult
from quartz.kernel.host_bash import DEFAULT_INLINE_WAIT_S, HostBashManager


def _manager(tmp_path: Path) -> HostBashManager:
    return HostBashManager(
        cwd=tmp_path,
        spawn_spec=lambda _cmd: (None, None, None),
        on_bg_update=lambda *_args: None,
        on_event=lambda _ev: None,
        bridge_enabled=lambda: False,
    )


class TestBoundedInlineWait:
    async def test_never_exiting_command_returns_control(self, tmp_path: Path) -> None:
        """A server must not block the cell; it stays running for a later cell."""
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=1)
        try:
            cell_id = "cell-server"
            bm.begin_cell(cell_id)
            started = bm.start_bash("python3 -m http.server 0", timeout=None, cell_id=cell_id)
            pid = int(started["pid"])

            began = time.monotonic()
            out = await bm.run_cell_jobs_inline(cell_id)
            elapsed = time.monotonic() - began

            assert elapsed < 5, f"inline wait was not bounded: {elapsed:.1f}s"
            assert "still running" in out
            assert str(pid) in out
            assert "NOT killed" in out
            # It is genuinely still alive and pollable afterwards.
            assert bm.running_count() == 1
            assert any(j["pid"] == pid for j in bm.running_jobs())
        finally:
            bm.close_all()

    async def test_short_command_is_inlined_as_before(self, tmp_path: Path) -> None:
        """Under the budget, behaviour is unchanged: full output is inlined."""
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=30)
        try:
            cell_id = "cell-short"
            bm.begin_cell(cell_id)
            bm.start_bash("echo hello-inline", timeout=30, cell_id=cell_id)
            out = await bm.run_cell_jobs_inline(cell_id)
            assert "hello-inline" in out
            assert "still running" not in out
        finally:
            bm.close_all()

    async def test_budget_zero_never_blocks(self, tmp_path: Path) -> None:
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=0)
        try:
            cell_id = "cell-zero"
            bm.begin_cell(cell_id)
            bm.start_bash("sleep 30", timeout=30, cell_id=cell_id)
            began = time.monotonic()
            out = await bm.run_cell_jobs_inline(cell_id)
            assert time.monotonic() - began < 3
            assert "still running" in out
        finally:
            bm.close_all()

    async def test_none_restores_unbounded_wait(self, tmp_path: Path) -> None:
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=None)
        try:
            cell_id = "cell-unbounded"
            bm.begin_cell(cell_id)
            bm.start_bash("sleep 1; echo done-unbounded", timeout=30, cell_id=cell_id)
            out = await bm.run_cell_jobs_inline(cell_id)
            assert "done-unbounded" in out
        finally:
            bm.close_all()

    async def test_timed_out_job_stays_awaitable(self, tmp_path: Path) -> None:
        """After a bounded cutover the model can still await the same handle to completion."""
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=0.2)
        try:
            cell_id = "cell-later"
            bm.begin_cell(cell_id)
            bm.start_bash("sleep 1; echo later-output", timeout=30, cell_id=cell_id)
            out = await bm.run_cell_jobs_inline(cell_id)
            assert "still running" in out
            handle = next(iter(bm._running.values()))
            res = await asyncio.wait_for(handle, timeout=10)
            assert "later-output" in res.output
        finally:
            bm.close_all()


class TestRecoveringACutoverJob:
    async def test_output_readable_after_cutover(self, tmp_path: Path) -> None:
        """A job cut off by the budget must still yield its output by pid."""
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=0)
        try:
            cell_id = "cell-recover"
            bm.begin_cell(cell_id)
            started = bm.start_bash("echo partial-line; sleep 5; echo tail-line", cell_id=cell_id)
            pid = int(started["pid"])
            out = await bm.run_cell_jobs_inline(cell_id)
            assert "still running" in out
            found, text = bm.output_job(pid)
            for _ in range(50):  # the reader task drains the pipe a tick later
                if "partial-line" in text:
                    break
                await asyncio.sleep(0.1)
                found, text = bm.output_job(pid)
            assert found and "partial-line" in text
            assert "wait_job" in out and "job_output" in out
        finally:
            bm.close_all()

    async def test_wait_job_collects_the_rest(self, tmp_path: Path) -> None:
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=0)
        try:
            cell_id = "cell-waitjob"
            bm.begin_cell(cell_id)
            started = bm.start_bash("sleep 1; echo finished-later", cell_id=cell_id)
            pid = int(started["pid"])
            await bm.run_cell_jobs_inline(cell_id)
            res = await bm.wait_job(pid)
            assert "finished-later" in res["output"]
            assert res["exit_code"] == 0
        finally:
            bm.close_all()


class TestBashResultErgonomics:
    def test_result_reports_pid_and_stopped(self) -> None:
        """`await bash(...)` yields a finished result; .pid/.running must not raise."""
        res = BashResult(exit_code=0, output="hi", duration=0.1, pid=4321)
        assert res.pid == 4321
        assert res.running is False
        assert res.returncode == 0

    def test_result_pid_defaults_to_none(self) -> None:
        assert BashResult(exit_code=0, output="", duration=0.0).pid is None


def test_default_budget_is_two_minutes() -> None:
    assert DEFAULT_INLINE_WAIT_S == 120.0
