"""Terminal slash-command flows: screens, pickers, and printed fallbacks."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rich.console import Console

import quartz.tui.command_modals as command_modals
import quartz.tui.modals as modals
import quartz.tui.render as render
from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.core.session import Session
from quartz.settings import DEFAULT_COMPACT_RESERVE_TOKENS
from quartz.tui.command_modals import _handle_slash_command_async
from quartz.tui.render import BlockPrinter


@pytest.fixture()
def captured_output(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    monkeypatch.setattr(render, "console", test_console)
    monkeypatch.setattr(render, "printer", BlockPrinter(test_console))
    return buf


def _make_interactive_rt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentRuntime:
    monkeypatch.setenv("SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    sess = Session.create(tmp_path)
    return AgentRuntime(
        cwd=tmp_path,
        kernel=MagicMock(),  # type: ignore[arg-type]
        client=SimpleNamespace(),  # type: ignore[arg-type]
        provider_name="deepseek",
        model="deepseek-flash",
        effort="high",
        system_prompt="You are helpful.",
        active_session=sess,
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=128_000,
        compact_reserve_tokens=16_384,
        keep_recent_tokens=32_000,
        progress_every=5,
        verbose=False,
        plain_output=True,
        headless=False,
    )


class _FakeDock:
    """The slice of TextualDock a command handler touches."""

    is_running = True
    theme = "quartz-ansi"

    def __init__(self, answers: list[object] | None = None) -> None:
        self.asked: list[object] = []
        self.answers = list(answers or [])
        self.applied: list[str] = []

    async def ask(self, screen: object) -> object:
        self.asked.append(screen)
        return self.answers.pop(0) if self.answers else None

    def apply_theme(self, name: str) -> str:
        self.theme = name
        self.applied.append(name)
        return name

    def _refresh_bg_count(self) -> None:
        return None


def _use_dock(monkeypatch: pytest.MonkeyPatch, dock: object | None) -> None:
    monkeypatch.setattr(command_modals, "get_active_dock", lambda: dock)
    monkeypatch.setattr(modals, "get_active_dock", lambda: dock)


async def test_settings_opens_the_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    del captured_output
    from quartz.tui.settings_screen import SettingsScreen

    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock()
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/settings") is False
    assert len(dock.asked) == 1
    assert isinstance(dock.asked[0], SettingsScreen)


async def test_settings_prints_the_overview_without_a_dock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    _use_dock(monkeypatch, None)

    assert await _handle_slash_command_async(rt, "/settings") is False
    out = captured_output.getvalue()
    assert "reserve_tokens" in out
    assert f"{DEFAULT_COMPACT_RESERVE_TOKENS:,}" in out


async def test_settings_with_an_argument_never_opens_a_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    del captured_output
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock()
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/settings progress 15") is False
    assert dock.asked == []
    assert rt.progress_every == 15


async def test_jobs_opens_the_activity_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.tui.activity_screen import ActivityScreen

    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock()
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/jobs") is False
    assert isinstance(dock.asked[0], ActivityScreen)


async def test_jobs_without_a_dock_prints_the_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    rt.kernel.running_bash_jobs.return_value = []  # type: ignore[attr-defined]
    _use_dock(monkeypatch, None)

    assert await _handle_slash_command_async(rt, "/jobs") is False
    assert "No background jobs running." in captured_output.getvalue()


async def test_theme_opens_the_preview_picker_and_persists_the_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock(answers=["nord"])
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/theme") is False
    assert dock.applied == ["nord"]
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["theme"] == "nord"
    assert "nord" in captured_output.getvalue()


async def test_theme_cancelled_saves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    del captured_output
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    _use_dock(monkeypatch, _FakeDock(answers=[None]))

    assert await _handle_slash_command_async(rt, "/theme") is False
    assert not (tmp_path / "config.json").exists()


async def test_theme_list_names_every_selectable_theme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    _use_dock(monkeypatch, None)

    assert await _handle_slash_command_async(rt, "/theme list") is False
    out = captured_output.getvalue()
    for name in ("quartz-ansi", "nord", "gruvbox"):
        assert name in out


async def test_an_unknown_theme_is_rejected_with_the_available_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    _use_dock(monkeypatch, None)

    assert await _handle_slash_command_async(rt, "/theme nosuchtheme") is False
    out = captured_output.getvalue()
    assert "Unknown theme" in out
    assert "quartz-ansi" in out
    assert not (tmp_path / "config.json").exists()


async def test_a_named_theme_applies_live_and_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock()
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/theme gruvbox") is False
    assert dock.applied == ["gruvbox"]
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["theme"] == "gruvbox"
    assert "brings its own accents" in captured_output.getvalue()


async def test_mcp_opens_the_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.tui.mcp_screen import McpScreen

    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock()
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/mcp") is False
    assert isinstance(dock.asked[0], McpScreen)


async def test_mcp_with_an_argument_prints_instead_of_opening_a_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock()
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/mcp list") is False
    assert dock.asked == []
    assert captured_output.getvalue().strip() != ""
