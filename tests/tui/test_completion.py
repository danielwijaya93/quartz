"""Slash-command and @file completion as the docks drive it."""

from __future__ import annotations

from pathlib import Path

from quartz.tui.completion import CompletionEngine


def test_slash_command_autocomplete(tmp_path: Path) -> None:
    engine = CompletionEngine(tmp_path)
    assert [c.value for c in engine.complete("/co")] == ["/continue", "/compact"]

    all_commands = [c.value for c in engine.complete("/")]
    assert "/helpers" in all_commands
    assert "/usage" in all_commands
    # A command that is gone must not still be offered.
    assert "/expand" not in all_commands


def test_at_file_autocomplete(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "ignored.py").write_text("", encoding="utf-8")

    engine = CompletionEngine(tmp_path)
    values = [c.value for c in engine.complete("check @app")]
    assert "@src/app.py" in values
    assert not any("ignored.py" in v for v in values)


def test_no_completion_for_plain_prose(tmp_path: Path) -> None:
    engine = CompletionEngine(tmp_path)
    assert engine.complete("just some words") == []
    assert engine.complete("") == []
