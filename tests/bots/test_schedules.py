"""Tests for plain-English bot schedule parsing, next-run computation, and persistence."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from quartz.bots.schedules import BotScheduleStore, compute_next_run, parse_schedule


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("every 30 minutes", "*/30 * * * *"),
        ("every 15m", "*/15 * * * *"),
        ("every 2 hours", "0 */2 * * *"),
        ("hourly", "0 * * * *"),
        ("heartbeat", "*/30 * * * *"),
        ("daily at 9am", "0 9 * * *"),
        ("every day at 18:30", "30 18 * * *"),
        ("every weekday at 8:30am", "30 8 * * 1-5"),
        ("every weekend at 10am", "0 10 * * 0,6"),
        ("every monday at 10am", "0 10 * * 1"),
        ("every mon, wed, fri at 5:15pm", "15 17 * * 1,3,5"),
        ("0 9 * * 1-5", "0 9 * * 1-5"),
    ],
)
def test_parse_schedule_happy_paths(text: str, expected: str) -> None:
    assert parse_schedule(text) == expected


@pytest.mark.parametrize("bad", ["", "   ", "every 99 minutes", "sometimes maybe", "99 * * * *"])
def test_parse_schedule_rejects_invalid(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_schedule(bad)


def test_compute_next_run_weekday_and_interval() -> None:
    # Friday 2026-12-04 10:00 -> next weekday at 9am is Monday 2026-12-07 09:00
    tz = dt.UTC
    fri = dt.datetime(2026, 12, 4, 10, 0, tzinfo=tz)
    nxt = compute_next_run("0 9 * * 1-5", after=fri)
    assert nxt == dt.datetime(2026, 12, 7, 9, 0, tzinfo=tz)

    # Every 30 minutes after 10:12 -> 10:30
    t = dt.datetime(2026, 12, 4, 10, 12, tzinfo=tz)
    nxt_30 = compute_next_run("*/30 * * * *", after=t)
    assert nxt_30 == dt.datetime(2026, 12, 4, 10, 30, tzinfo=tz)


def test_bot_schedule_store_crud(tmp_path: Path) -> None:
    store = BotScheduleStore(tmp_path)
    assert store.list_schedules() == []

    created = store.create(
        name="Morning PR Check",
        schedule_text="every weekday at 9am",
        prompt="Summarize open PRs",
    )
    assert created.cron == "0 9 * * 1-5"
    assert created.enabled is True
    assert created.next_run_at is not None

    paused = store.update(created.id, enabled=False)
    assert paused.enabled is False
    assert paused.next_run_at is None

    resumed = store.update(created.id, enabled=True, schedule_text="every 15 minutes")
    assert resumed.enabled is True
    assert resumed.cron == "*/15 * * * *"
    assert resumed.next_run_at is not None

    recorded = store.record_run(created.id, status="ok", summary="2 PRs ready to merge", advance_next=True)
    assert recorded is not None
    assert recorded.last_status == "ok"
    assert recorded.last_summary == "2 PRs ready to merge"

    assert store.delete(created.id) is True
    assert store.delete(created.id) is False
    assert store.list_schedules() == []


def test_bot_schedule_script_only_and_validation(tmp_path: Path) -> None:
    store = BotScheduleStore(tmp_path)

    # Reject empty prompt + empty script
    with pytest.raises(ValueError, match="prompt or a Python check script"):
        store.create(name="Empty", schedule_text="every 5 minutes", prompt="", script="")

    # Script-only schedule is valid
    created = store.create(
        name="CI Watch",
        schedule_text="every 5 minutes",
        script='trigger("CI failed")',
    )
    assert created.prompt == ""
    assert created.script == 'trigger("CI failed")'
    assert created.to_dict()["script"] == 'trigger("CI failed")'

    # Updating script while clearing prompt stays valid; clearing both fails
    updated = store.update(created.id, script='if False: trigger("nope")')
    assert updated.script == 'if False: trigger("nope")'
    with pytest.raises(ValueError, match="prompt or a Python check script"):
        store.update(created.id, script="")
