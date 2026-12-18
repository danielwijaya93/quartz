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
        (
            InputContext(has_completions=True, has_command_output=True, turn_running=True),
            EscapeAction.CANCEL_COMPLETION,
        ),
        (InputContext(has_command_output=True, turn_running=True), EscapeAction.DISMISS_COMMAND_OUTPUT),
        (InputContext(has_command_output=True), EscapeAction.DISMISS_COMMAND_OUTPUT),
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


def test_divider_is_hint_free_but_shows_transient_state():
    from quartz.tui.native_renderer import format_divider_text

    # No permanent key hints while running: Esc/Enter behaviour is unchanged
    # and lives in /help; repeating it on every frame is noise.
    plain = format_divider_text(width=120).plain
    assert "Esc to abort" not in plain
    assert "Enter to steer" not in plain
    assert "Enter to queue" not in plain
    assert set(plain) == {"─"}

    # Transient state still surfaces.
    assert "2 queued" in format_divider_text(width=120, queued_count=2).plain
    assert "Aborting..." in format_divider_text(width=120, aborting=True).plain


# --- from test_cli_selection.py ---


@pytest.mark.parametrize(
    ("env_value", "platform", "expected"),
    [
        pytest.param(None, None, "native", id="default"),
        pytest.param("plain", None, "plain", id="plain"),
        pytest.param("prompt", None, "native", id="retired-prompt-dock"),
        pytest.param("textual", None, "native", id="retired-textual-dock"),
        pytest.param("something-else", None, "native", id="unknown-falls-back"),
        pytest.param("native", "win32", "native", id="windows-uses-native-vt100"),
    ],
)
def test_tui_selection(
    monkeypatch: pytest.MonkeyPatch, env_value: str | None, platform: str | None, expected: str
) -> None:
    if env_value is None:
        monkeypatch.delenv("QUARTZ_TUI", raising=False)
    else:
        monkeypatch.setenv("QUARTZ_TUI", env_value)
    if platform is not None:
        monkeypatch.setattr(cli.sys, "platform", platform)
    assert cli._select_tui() == expected
