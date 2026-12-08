"""Tests for choosing the interactive front end from QUARTZ_TUI."""

from __future__ import annotations

import pytest

import quartz.cli.app as cli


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
