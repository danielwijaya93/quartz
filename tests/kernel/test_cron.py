"""Tests for cron expression parsing, HostCronManager, kernel RPC, notices, TUI, and /cron."""

from __future__ import annotations

import datetime
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from quartz.core.background import format_bash_events, is_bash_notice_text
from quartz.core.commands import COMMAND_REGISTRY, cmd_jobs, cmd_schedule
from quartz.core.prompt import build_system_prompt
from quartz.kernel.client import KernelClient
from quartz.kernel.cron import (
    CronSchedule,
    HostCronManager,
    IntervalSchedule,
    describe_schedule,
    parse_cron_command_arg,
    parse_schedule,
)
from quartz.kernel.intent import describe_cell_intent
from quartz.tui.native_keys import KeyEvent
from quartz.tui.native_renderer import build_progress_renderable
from quartz.tui.native_screens import NativeActivityScreen


class TestCronParser:
    def test_five_field_every_10_minutes(self) -> None:
        sched = parse_schedule("*/10 * * * *")
        assert isinstance(sched, CronSchedule)
        base = datetime.datetime(2026, 12, 16, 12, 10, 34)
        assert sched.next_after(base) == datetime.datetime(2026, 12, 16, 12, 20, 0)

    def test_five_field_weekdays_morning(self) -> None:
        sched = parse_schedule("30 9 * * 1-5")
        assert isinstance(sched, CronSchedule)
        # 2026-12-18 is Friday; after 09:30 -> Monday 2026-12-21 09:30
        fri = datetime.datetime(2026, 12, 18, 9, 30, 0)
        assert sched.next_after(fri) == datetime.datetime(2026, 12, 21, 9, 30, 0)

    def test_named_months_and_weekdays_and_sunday_7(self) -> None:
        sched = parse_schedule("0 12 * JAN 7")
        assert isinstance(sched, CronSchedule)
        assert sched.months == frozenset({1})
        assert sched.dows == frozenset({0})
        # 2026-12-16 -> first Sunday in Jan 2027 is Jan 3, 2027
        nxt = sched.next_after(datetime.datetime(2026, 12, 16, 0, 0))
        assert nxt == datetime.datetime(2027, 1, 3, 12, 0)

    def test_dom_and_dow_both_restricted_uses_union(self) -> None:
        # 15th of month OR Monday (dow=1)
        sched = parse_schedule("0 8 15 * 1")
        assert isinstance(sched, CronSchedule)
        # 2026-12-13 is Sunday -> Monday Dec 14 matches dow=1, Tuesday Dec 15 matches dom=15
        nxt1 = sched.next_after(datetime.datetime(2026, 12, 13, 8, 0))
        assert nxt1 == datetime.datetime(2026, 12, 14, 8, 0)
        nxt2 = sched.next_after(nxt1)
        assert nxt2 == datetime.datetime(2026, 12, 15, 8, 0)

    def test_aliases(self) -> None:
        hourly = parse_schedule("@hourly")
        assert isinstance(hourly, CronSchedule)
        assert hourly.next_after(datetime.datetime(2026, 12, 16, 12, 5)) == datetime.datetime(2026, 12, 16, 13, 0)

    def test_interval_shorthand(self) -> None:
        sched = parse_schedule("10m")
        assert isinstance(sched, IntervalSchedule)
        assert sched.seconds == 600.0
        assert sched.one_shot is False
        base = datetime.datetime(2026, 12, 16, 12, 0, 0)
        assert sched.next_after(base) == datetime.datetime(2026, 12, 16, 12, 10, 0)

        once = parse_schedule("in 5m")
        assert isinstance(once, IntervalSchedule)
        assert once.seconds == 300.0
        assert once.one_shot is True

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "* * *",
            "60 * * * *",
            "* 25 * * *",
            "*/0 * * * *",
            "5-2 * * * *",
            "0 0 31 2 *",
            "0.01s",
            "not-a-cron",
        ],
    )
    def test_invalid_schedules_raise(self, bad: str) -> None:
        with pytest.raises(ValueError):
            parse_schedule(bad)

    def test_describe_schedule(self) -> None:
        assert describe_schedule("*/10 * * * *") == "every 10 minutes"
        assert describe_schedule("* * * * *") == "every minute"
        assert describe_schedule("0 * * * *") == "every hour"
        assert describe_schedule("0 */2 * * *") == "every 2 hours"
        assert describe_schedule("30 9 * * *") == "daily at 09:30"
        assert describe_schedule("30 9 * * 1-5") == "weekdays at 09:30"
        assert describe_schedule("10m") == "every 10 minutes"
        assert describe_schedule("1h") == "every hour"
        assert describe_schedule("in 10m") == "in 10 minutes"
        assert describe_schedule("in 1m") == "in 1 minute"

    def test_parse_cron_command_arg(self) -> None:
        assert parse_cron_command_arg("*/10 * * * * Check progress now") == (
            "*/10 * * * *",
            "Check progress now",
        )
        assert parse_cron_command_arg("10m Check progress") == ("10m", "Check progress")
        assert parse_cron_command_arg("in 5m Remind me") == ("in 5m", "Remind me")
        assert parse_cron_command_arg("@hourly Sync status") == ("@hourly", "Sync status")
        with pytest.raises(ValueError):
            parse_cron_command_arg("10m")
        with pytest.raises(ValueError):
            parse_cron_command_arg("bad arg")


class TestHostCronManager:
    def test_fires_and_auto_completes_on_max_runs(self) -> None:
        events: list[dict[str, Any]] = []
        done = threading.Event()
        bg_updates = 0

        def _on_bg() -> None:
            nonlocal bg_updates
            bg_updates += 1

        def _on_ev(ev: dict[str, Any]) -> None:
            events.append(ev)
            if len(events) >= 2:
                done.set()

        mgr = HostCronManager(on_bg_update=_on_bg, on_event=_on_ev)
        try:
            job = mgr.add("0.08s", "Check benchmarks", max_runs=2)
            assert job["id"] == "cron-1"
            assert mgr.running_count() == 1
            assert done.wait(timeout=2.0)
            assert len(events) == 2
            assert events[0]["event"] == "cron_fire"
            assert events[0]["runs"] == 1
            assert events[0]["max_runs"] == 2
            assert events[1]["runs"] == 2
            assert mgr.running_count() == 0
            finished = mgr.finished_jobs()
            assert len(finished) == 1
            assert finished[0]["status"] == "done"
            assert bg_updates >= 2
        finally:
            mgr.close_all()

    def test_cancel_and_describe_output(self) -> None:
        events: list[dict[str, Any]] = []
        mgr = HostCronManager(on_bg_update=lambda: None, on_event=events.append)
        try:
            job = mgr.add("*/10 * * * *", "Check Harbor A/B benchmarks")
            job_id = job["id"]
            found, details = mgr.describe_job_output(job_id)
            assert found is True
            assert "*/10 * * * *" in details
            assert "Check Harbor A/B benchmarks" in details

            assert mgr.cancel(job_id) is True
            assert mgr.cancel(job_id) is False
            assert mgr.running_count() == 0
            assert events == []
        finally:
            mgr.close_all()


@pytest.mark.asyncio
async def test_kernel_client_cron_end_to_end(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path, prewarm=False)
    await kernel.astart()
    try:
        res = await kernel.exec_cell(
            "info = cron('0.1s', 'Ping progress', max_runs=1)\nactive = cron_list()\nprint(info['id'], len(active))"
        )
        assert res.ok, res.stderr
        assert "cron-1 1" in res.stdout
        assert kernel.running_bash_count() == 1
        jobs = kernel.running_bash_jobs()
        assert any(j.get("pid") == "cron-1" and j.get("kind") == "cron" for j in jobs)

        # Wait for the cron_fire event via BaseKernel.wait_event
        woke = await kernel.wait_event(timeout=2.0)
        assert woke is True
        events = kernel.drain_events()
        assert any(ev.get("event") == "cron_fire" and ev.get("id") == "cron-1" for ev in events)
        assert kernel.running_bash_count() == 0

        # Schedule a long cron and cancel it from a second cell
        res2 = await kernel.exec_cell("print(cron('*/10 * * * *', 'Long check')['id'])")
        assert res2.ok, res2.stderr
        assert "cron-2" in res2.stdout
        assert kernel.running_bash_count() == 1

        res3 = await kernel.exec_cell("print(cron_cancel('cron-2'))")
        assert res3.ok, res3.stderr
        assert "True" in res3.stdout
        assert kernel.running_bash_count() == 0
    finally:
        await kernel.aclose()


def test_format_cron_notice_and_detection() -> None:
    notice = format_bash_events(
        [
            {
                "type": "event",
                "event": "cron_fire",
                "id": "cron-1",
                "schedule": "*/10 * * * *",
                "prompt": "Check benchmark progress",
                "runs": 1,
                "max_runs": None,
            }
        ]
    )
    assert notice is not None
    assert notice.startswith('[cron id:cron-1 schedule:"*/10 * * * *" run:1]')
    assert "Check benchmark progress" in notice
    assert is_bash_notice_text(notice) is True


def test_prompt_and_intent_for_cron(tmp_path: Path) -> None:
    interactive_prompt = build_system_prompt(tmp_path, headless=False)
    headless_prompt = build_system_prompt(tmp_path, headless=True)
    assert "cron(schedule, prompt, max_runs=None, once=False)" in interactive_prompt
    assert "cron(schedule, prompt, max_runs=None, once=False)" not in headless_prompt

    assert describe_cell_intent("cron('*/10 * * * *', 'Check progress')") == (
        "Schedule cron (*/10 * * * *: Check progress)"
    )
    assert describe_cell_intent("cron_list()") == "List crons"
    assert describe_cell_intent("cron_cancel('cron-1')") == "Cancel cron cron-1"


def test_dock_progress_and_activity_screen_and_slash_commands(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path, prewarm=False)
    rt: Any = SimpleNamespace(kernel=kernel)
    try:
        assert COMMAND_REGISTRY.get("/cron") is COMMAND_REGISTRY.get("/schedule")

        # /schedule add, list, /jobs, cancel
        res_add = cmd_schedule(rt, "*/10 * * * * Check Harbor A/B benchmarks")
        assert res_add is not None
        assert res_add.kind == "text"
        assert "cron-1" in res_add.body

        res_list = cmd_schedule(rt, "")
        assert res_list is not None
        assert res_list.kind == "list"
        assert len(res_list.items) == 1
        assert res_list.items[0]["id"] == "cron-1"

        res_jobs = cmd_jobs(rt, "")
        assert res_jobs is not None
        assert res_jobs.kind == "list"
        assert res_jobs.items[0]["kind"] == "cron"

        # Dock progress renderable
        renderable = build_progress_renderable(
            aborting=False,
            replaying=False,
            replay_queued=0,
            live=None,
            status=None,
            jobs=kernel.running_bash_jobs(),
        )
        assert renderable is not None

        # Activity screen list + detail + cancel via 'k'
        screen = NativeActivityScreen(rt)
        lines, _ = screen.render(100)
        rendered = "\n".join(lines)
        assert "cron-1" in rendered
        assert "every 10 minutes" in rendered

        screen.handle_event(KeyEvent("enter"))
        detail_lines, _ = screen.render(100)
        detail_text = "\n".join(detail_lines)
        assert "Check Harbor A/B benchmarks" in detail_text

        screen.handle_event(KeyEvent("k"))
        assert kernel.running_bash_count() == 0
        assert "Cancelled cron-1" in screen._status

        # /schedule one-shot "in 5m" sets max_runs=1, and /schedule clear cancels all
        cmd_schedule(rt, "in 5m Remind me once")
        cmd_schedule(rt, "20m Second")
        listed = kernel.list_crons()
        assert len(listed) == 2
        assert listed[0]["max_runs"] == 1
        assert listed[0]["description"] == "in 5 minutes"
        res_clear = cmd_schedule(rt, "clear")
        assert res_clear is not None
        assert "Cancelled 2 schedules." in res_clear.body
        assert kernel.running_bash_count() == 0
    finally:
        kernel.close()


def test_dock_bg_jobs_panel_layout_matches_screenshot_style() -> None:
    import io
    import re

    from rich.console import Console
    from rich.text import Text

    from quartz.tui.native_editor import TextBuffer
    from quartz.tui.native_renderer import build_bg_jobs_renderable, format_divider_text, render_dock_frame

    ansi_re = re.compile(r"\x1b\[[0-9;]*m")
    t1 = datetime.datetime(2026, 12, 16, 12, 6, 46).astimezone().timestamp()
    t2 = datetime.datetime(2026, 12, 16, 12, 6, 51).astimezone().timestamp()
    t3 = datetime.datetime(2026, 12, 16, 12, 10, 34).astimezone().timestamp()
    jobs = [
        {
            "pid": 101,
            "kind": "bash",
            "command": "rm -rf ~/harbor-jobs/bench-tb2-baseline-10 && echo ok",
            "started_at": t1,
        },
        {
            "pid": 102,
            "kind": "bash",
            "command": "rm -rf ~/harbor-jobs/bench-tb2-nohelpers-10 && echo ok",
            "started_at": t2,
        },
        {
            "pid": "cron-1",
            "kind": "cron",
            "description": "every 10 minutes",
            "schedule": "*/10 * * * *",
            "started_at": t3,
        },
    ]

    # Direct panel render: newest-first, timestamped, single-line truncated
    buf = io.StringIO()
    Console(file=buf, force_terminal=False, width=72, color_system=None).print(build_bg_jobs_renderable(jobs, width=72))
    panel_lines = [line.rstrip() for line in buf.getvalue().splitlines() if line.strip()]
    assert len(panel_lines) == 3
    assert panel_lines[0] == "  ● [12:10:34] cron (every 10 minutes) running"
    assert panel_lines[1].startswith("  ● [12:06:51] rm -rf ~/harbor-jobs/")
    assert panel_lines[1].endswith(" running")
    assert panel_lines[2].startswith("  ● [12:06:46] rm -rf ~/harbor-jobs/")
    assert panel_lines[2].endswith(" running")

    # Full dock frame: bg jobs appear below prompt box and above banner even when progress is active
    frame_lines, _ = render_dock_frame(
        width=80,
        progress=Text("Thinking..."),
        divider_top=format_divider_text(width=80),
        editor=TextBuffer("", multiline=True),
        completions=None,
        banner=Text("~/repo · main   model · bg x3 · /jobs"),
        bg_jobs=jobs,
    )
    plain = [ansi_re.sub("", ln) for ln in frame_lines]
    thinking_idx = next(i for i, ln in enumerate(plain) if "Thinking..." in ln)
    prompt_idx = next(i for i, ln in enumerate(plain) if "❯" in ln)
    cron_idx = next(i for i, ln in enumerate(plain) if "cron (every 10 minutes) running" in ln)
    banner_idx = next(i for i, ln in enumerate(plain) if "bg x3 · /jobs" in ln)
    assert thinking_idx < prompt_idx < cron_idx < banner_idx

    # Overflow indicator when > max_rows
    many = [{"pid": i, "kind": "bash", "command": f"echo {i}", "started_at": t1 + i} for i in range(7)]
    buf2 = io.StringIO()
    Console(file=buf2, force_terminal=False, width=80, color_system=None).print(
        build_bg_jobs_renderable(many, width=80, max_rows=3)
    )
    assert "+4 more · /jobs" in buf2.getvalue()


class TestCronPersistence:
    def test_persist_reload_and_overdue_fires_once(self, tmp_path: Path) -> None:
        persist = tmp_path / "cron" / "sess-1.json"
        events1: list[dict[str, Any]] = []
        m1 = HostCronManager(on_event=events1.append, persist_file=persist)
        future = m1.add("10m", "Future job")
        oneshot = m1.add("in 10m", "One shot job")
        assert persist.is_file()
        saved = json.loads(persist.read_text(encoding="utf-8"))
        assert {j["id"] for j in saved["jobs"]} == {future["id"], oneshot["id"]}

        # Make the one-shot overdue, as if the host died before it fired.
        for j in saved["jobs"]:
            if j["id"] == oneshot["id"]:
                j["next_run_at"] = time.time() - 5
        persist.write_text(json.dumps(saved), encoding="utf-8")
        m1.close_all()

        events2: list[dict[str, Any]] = []
        m2 = HostCronManager(on_event=events2.append, persist_file=persist)
        try:
            assert m2.load_persisted() == 2
            assert {j["id"] for j in m2.list_jobs()} == {future["id"], oneshot["id"]}
            deadline = time.time() + 3
            while time.time() < deadline and not any(e.get("prompt") == "One shot job" for e in events2):
                time.sleep(0.02)
            fired = [e for e in events2 if e.get("event") == "cron_fire" and e.get("prompt") == "One shot job"]
            assert len(fired) == 1
            # One-shot is finished and removed from the persist file on save.
            assert m2.cancel(future["id"]) is True
            saved2 = json.loads(persist.read_text(encoding="utf-8"))
            assert saved2["jobs"] == []
        finally:
            m2.close_all()

    def test_no_persist_file_noop(self, tmp_path: Path) -> None:
        m = HostCronManager(on_event=lambda _e: None)
        try:
            assert m.load_persisted() == 0
            m.set_persist_file(tmp_path / "x.json", load=True)
            assert m.list_jobs() == []
        finally:
            m.close_all()
