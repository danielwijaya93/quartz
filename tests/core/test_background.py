"""Tests for `[bash-done]` notice formatting."""

from __future__ import annotations

from quartz.core.background import format_bash_events


def test_format_done_notice_keeps_old_shape() -> None:
    notice = format_bash_events(
        [
            {
                "event": "bash_done",
                "pid": 7,
                "command": "make",
                "exit_code": 0,
                "duration": 1.25,
                "timed_out": True,
                "tail": "ok",
            }
        ]
    )
    assert notice == (
        "[bash-done pid:7 exit:0 duration:1.25s timed_out:true]\n"
        "command: make\ntail:\nok"
    )


def test_format_ignores_junk_and_reports_each_done() -> None:
    notice = format_bash_events(
        [
            {"event": "something_else"},
            {"event": "bash_done", "pid": 1, "command": "a", "exit_code": 0, "duration": 1},
            {"event": "bash_done", "pid": 2, "command": "b", "exit_code": 1, "duration": 2},
        ]
    )
    assert notice is not None
    assert notice.count("[bash-done") == 2
    assert "[bash-done pid:2 exit:1 duration:2s]" in notice


def test_format_events_with_nothing_usable_is_none() -> None:
    assert format_bash_events([]) is None
    assert format_bash_events([{"event": "other"}]) is None
