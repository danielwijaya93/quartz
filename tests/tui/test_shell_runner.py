"""Tests for `!command` TUI shell runner, password modal hardening, and submit routing."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from quartz.core.shell_command import ShellCommandResult
from quartz.tui.dock_turn import handle_submitted_idle
from quartz.tui.input_actions import SubmitAction, decide_submit
from quartz.tui.native_keys import KeyEvent
from quartz.tui.native_modals import NativeTextPrompt
from quartz.tui.shell_runner import (
    handle_shell_command_async,
    render_shell_command_result,
)


def test_decide_submit_treats_bang_as_local_command_while_running() -> None:
    assert decide_submit("!ls", turn_running=True, submit_mode="steer") is SubmitAction.RUN_LOCAL_COMMAND
    assert decide_submit("!sudo reboot", turn_running=True, submit_mode="queue") is SubmitAction.RUN_LOCAL_COMMAND
    assert decide_submit("!ls", turn_running=False) is SubmitAction.RUN


def test_native_text_prompt_secret_preserves_spaces_and_clears_buffer() -> None:
    modal = NativeTextPrompt("Password", secret=True, title="sudo password", strip=False)
    for ch in "  pw 123  ":
        modal.handle_event(KeyEvent(ch, ch))
    modal.handle_event(KeyEvent("enter"))
    assert modal._result == "  pw 123  "
    assert modal._buf.text == ""


def test_native_text_prompt_secret_clears_buffer_on_cancel() -> None:
    modal = NativeTextPrompt("Password", secret=True, title="sudo password", strip=False)
    for ch in "secret":
        modal.handle_event(KeyEvent(ch, ch))
    modal.handle_event(KeyEvent("escape"))
    assert modal._result is None
    assert modal._buf.text == ""


def test_render_shell_command_result_does_not_interpret_rich_markup() -> None:
    res = ShellCommandResult(
        command="echo '[red]literal[/red]'",
        returncode=0,
        stdout="[red]literal[/red]\n",
        stderr="",
    )
    rendered = render_shell_command_result(res, width=80)
    assert "[red]literal[/red]" in rendered.plain


def test_render_shell_command_result_nonzero_and_empty() -> None:
    empty_ok = render_shell_command_result(
        ShellCommandResult(command="true", returncode=0, stdout="", stderr=""),
        width=80,
    )
    assert "(no output)" in empty_ok.plain

    empty_err = render_shell_command_result(
        ShellCommandResult(command="false", returncode=2, stdout="", stderr=""),
        width=80,
    )
    assert "Exited with code 2" in empty_err.plain

    with_err = render_shell_command_result(
        ShellCommandResult(command="ls nope", returncode=1, stdout="", stderr="No such file"),
        width=80,
    )
    assert "No such file" in with_err.plain
    assert "exit 1" in with_err.plain


@pytest.mark.asyncio
async def test_handle_shell_command_async_runs_and_prints(tmp_path: Path) -> None:
    rt = SimpleNamespace(cwd=tmp_path)
    printed: list[Any] = []
    printer = SimpleNamespace(block=lambda item: printed.append(item))

    handled = await handle_shell_command_async(rt, "!echo hello_world", active_printer=printer)  # type: ignore[arg-type]
    assert handled is True
    combined = "\n".join(getattr(p, "plain", str(p)) for p in printed)
    assert "! echo hello_world" in combined
    assert "hello_world" in combined


@pytest.mark.asyncio
async def test_handle_shell_command_async_empty_bang_shows_usage(tmp_path: Path) -> None:
    rt = SimpleNamespace(cwd=tmp_path)
    printed: list[Any] = []
    printer = SimpleNamespace(block=lambda item: printed.append(item))

    handled = await handle_shell_command_async(rt, "!", active_printer=printer)  # type: ignore[arg-type]
    assert handled is True
    assert any("Usage: !<command>" in getattr(p, "plain", str(p)) for p in printed)


@pytest.mark.asyncio
async def test_handle_submitted_idle_runs_bang_without_llm_turn(tmp_path: Path) -> None:
    import threading

    rt = SimpleNamespace(cwd=tmp_path, messages=[], pending_images=[])
    printed: list[Any] = []
    printer = SimpleNamespace(block=lambda item: printed.append(item))
    dock = SimpleNamespace(
        rt=rt,
        _lock=threading.RLock(),
        _shell_task=None,
        terminal_width=80,
        exit=lambda: None,
        set_command_output=lambda _items: None,
        _refresh_bg_count=lambda: None,
        _invalidate=lambda: None,
        _execute_dock_turn=AsyncMock(),
    )

    await handle_submitted_idle(dock, "!echo local_only", active_printer=printer)  # type: ignore[arg-type]
    assert rt.messages == []
    dock._execute_dock_turn.assert_not_awaited()
    combined = "\n".join(getattr(p, "plain", str(p)) for p in printed)
    assert "local_only" in combined
