"""Key bindings and CLI backend selection.

Merged from `test_input_actions.py`, `test_cli_selection.py`.
"""

from __future__ import annotations

import pytest

import quartz.cli.app as cli
from quartz.tui.input_actions import (
    CtrlCAction,
    CtrlDAction,
    EnterAction,
    EscapeAction,
    InputContext,
    SubmitAction,
    decide_ctrl_c,
    decide_ctrl_d,
    decide_enter,
    decide_escape,
    decide_submit,
)


# --- from test_input_actions.py ---
@pytest.mark.parametrize(
    ("ctx", "expected"),
    [
        (InputContext(has_completions=True, turn_running=True), EscapeAction.CANCEL_COMPLETION),
        (InputContext(turn_running=True), EscapeAction.ABORT_TURN),
        (InputContext(draft="x"), EscapeAction.NOTHING),
        (InputContext(), EscapeAction.NOTHING),
    ],
)
def test_escape(ctx: InputContext, expected: EscapeAction) -> None:
    assert decide_escape(ctx) is expected
@pytest.mark.parametrize(
    ("ctx", "expected"),
    [
        (InputContext(turn_running=True, draft="abc"), CtrlCAction.ABORT_TURN),
        (InputContext(draft="abc"), CtrlCAction.CLEAR_DRAFT),
        (InputContext(), CtrlCAction.EXIT),
    ],
)
def test_ctrl_c(ctx: InputContext, expected: CtrlCAction) -> None:
    assert decide_ctrl_c(ctx) is expected
@pytest.mark.parametrize(
    ("ctx", "expected"),
    [
        (InputContext(), CtrlDAction.EXIT),
        (InputContext(draft="a"), CtrlDAction.NOTHING),
        (InputContext(turn_running=True), CtrlDAction.NOTHING),
    ],
)
def test_ctrl_d(ctx: InputContext, expected: CtrlDAction) -> None:
    assert decide_ctrl_d(ctx) is expected
def test_enter() -> None:
    assert decide_enter(InputContext(has_selected_completion=True), "x\\") is EnterAction.APPLY_COMPLETION
    assert decide_enter(InputContext(), "line\\") is EnterAction.INSERT_NEWLINE
    assert decide_enter(InputContext(), "line") is EnterAction.SUBMIT
@pytest.mark.parametrize(
    ("text", "running", "expected"),
    [
        ("   ", False, SubmitAction.IGNORE),
        ("   ", True, SubmitAction.IGNORE),
        ("hello", False, SubmitAction.RUN),
        ("/help", False, SubmitAction.RUN),
        ("/jobs", True, SubmitAction.RUN_LOCAL_COMMAND),
        ("also do x", True, SubmitAction.STEER),
    ],
)
def test_submit(text: str, running: bool, expected: SubmitAction) -> None:
    assert decide_submit(text, turn_running=running) is expected
def test_decide_submit_queue_mode():
    assert decide_submit("follow up", turn_running=True, submit_mode="queue") is SubmitAction.QUEUE
    assert decide_submit("steer me", turn_running=True, submit_mode="steer") is SubmitAction.STEER
    assert decide_submit("/jobs", turn_running=True, submit_mode="queue") is SubmitAction.RUN_LOCAL_COMMAND
def test_divider_shows_submit_mode_and_queued_count():
    from quartz.tui.textual_widgets import format_divider_text

    steer_text = format_divider_text(
        width=120, running=True, aborting=False, submit_mode="steer", queued_count=0,
    ).plain
    assert "Enter to steer" in steer_text
    # The toggle key lives in /help; repeating it here only widened the rule.
    assert "Ctrl+Q" not in steer_text

    queue_text = format_divider_text(
        width=120, running=True, aborting=False, submit_mode="queue", queued_count=2,
    ).plain
    assert "Enter to queue" in queue_text
    assert "2 queued" in queue_text

# --- from test_cli_selection.py ---
def test_defaults_to_textual(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QUARTZ_TUI", raising=False)
    assert cli._select_tui() == "textual"
def test_plain_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUARTZ_TUI", "plain")
    assert cli._select_tui() == "plain"
def test_retired_prompt_dock_falls_back_to_textual(monkeypatch: pytest.MonkeyPatch) -> None:
    # `prompt` selected the deleted prompt_toolkit dock; it must not resurrect it.
    monkeypatch.setenv("QUARTZ_TUI", "prompt")
    assert cli._select_tui() == "textual"
def test_unknown_value_falls_back_to_textual(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUARTZ_TUI", "something-else")
    assert cli._select_tui() == "textual"
def test_windows_falls_back_to_the_line_repl(monkeypatch: pytest.MonkeyPatch) -> None:
    # Textual has no inline driver on Windows, and the prompt_toolkit dock is gone.
    monkeypatch.setenv("QUARTZ_TUI", "textual")
    monkeypatch.setattr(cli.sys, "platform", "win32")
    assert cli._select_tui() == "plain"
