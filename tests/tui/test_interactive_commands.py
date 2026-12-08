"""Tests for interactive /settings and /jobs terminal UI handlers."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rich.console import Console

import quartz.tui.commands as commands
import quartz.tui.render as render
from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.core.session import Session
from quartz.settings import DEFAULT_COMPACT_RESERVE_TOKENS
from quartz.tui.commands import _handle_slash_command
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


def test_settings_interactive_updates_and_exits_on_esc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    del captured_output
    rt = _make_interactive_rt(tmp_path, monkeypatch)

    picks = iter(["progress", None])
    prompts = iter(["45"])
    seen_titles: list[str] = []

    def fake_pick(title: str, options: list[tuple[str, str]], current: str | None = None) -> str | None:
        del options, current
        seen_titles.append(title)
        return next(picks)

    monkeypatch.setattr(commands, "_pick_option", fake_pick)
    monkeypatch.setattr(commands, "_prompt_input", lambda label, **kw: next(prompts))

    assert _handle_slash_command(rt, "/settings") is False
    assert seen_titles == ["Settings", "Settings"]
    assert rt.progress_every == 45
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["progress_every"] == 45


def test_settings_interactive_cancel_input_returns_to_menu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    del captured_output
    rt = _make_interactive_rt(tmp_path, monkeypatch)

    picks = iter(["reserve", "reset", None])
    prompts = iter([None])

    monkeypatch.setattr(commands, "_pick_option", lambda title, options, current=None: next(picks))
    monkeypatch.setattr(commands, "_prompt_input", lambda label, **kw: next(prompts))

    assert _handle_slash_command(rt, "/settings") is False
    assert rt.compact_reserve_tokens == DEFAULT_COMPACT_RESERVE_TOKENS


def test_settings_direct_arg_skips_modal_in_interactive_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    del captured_output
    rt = _make_interactive_rt(tmp_path, monkeypatch)

    def fail_pick(*args: object, **kwargs: object) -> None:
        raise AssertionError("_pick_option should not be called when args are provided")

    monkeypatch.setattr(commands, "_pick_option", fail_pick)
    assert _handle_slash_command(rt, "/settings progress 15") is False
    assert rt.progress_every == 15


def test_jobs_no_running_jobs_prints_message_without_modal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    rt.kernel.running_bash_jobs.return_value = []  # type: ignore[attr-defined]

    def fail_pick(*args: object, **kwargs: object) -> None:
        raise AssertionError("_pick_option should not be called when no jobs are running")

    monkeypatch.setattr(commands, "_pick_option", fail_pick)
    assert _handle_slash_command(rt, "/jobs") is False
    assert "No background jobs running." in captured_output.getvalue()


def test_settings_opens_the_screen_when_the_dock_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.tui import command_modals
    from quartz.tui.settings_screen import SettingsScreen

    rt = _make_interactive_rt(tmp_path, monkeypatch)
    shown: list[SettingsScreen] = []
    dock = SimpleNamespace(is_running=True, run_screen=shown.append)
    monkeypatch.setattr(command_modals, "get_active_dock", lambda: dock)

    assert _handle_slash_command(rt, "/settings") is False
    assert len(shown) == 1
    assert isinstance(shown[0], SettingsScreen)


def test_the_theme_command_is_routed_to_the_terminal_handler() -> None:
    assert "/theme" in commands._TERMINAL_HANDLERS


def test_theme_opens_the_preview_picker_and_persists_the_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    from quartz.tui import command_modals

    rt = _make_interactive_rt(tmp_path, monkeypatch)
    seen: list[str] = []

    def pick(current: str) -> str:
        seen.append(current)
        return "nord"

    dock = SimpleNamespace(theme="quartz-ansi", pick_theme=pick, apply_theme=lambda name: name)
    monkeypatch.setattr(command_modals, "get_active_dock", lambda: dock)

    assert _handle_slash_command(rt, "/theme") is False
    assert seen == ["quartz-ansi"]
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["theme"] == "nord"
    assert "nord" in captured_output.getvalue()


def test_theme_without_an_argument_does_nothing_when_the_picker_is_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    del captured_output
    from quartz.tui import command_modals

    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = SimpleNamespace(theme="quartz-ansi", pick_theme=lambda current: None)
    monkeypatch.setattr(command_modals, "get_active_dock", lambda: dock)

    assert _handle_slash_command(rt, "/theme") is False
    assert not (tmp_path / "config.json").exists()


def test_theme_list_names_every_selectable_theme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    from quartz.tui.palette import theme_names

    rt = _make_interactive_rt(tmp_path, monkeypatch)
    assert _handle_slash_command(rt, "/theme list") is False
    out = captured_output.getvalue()
    for name in ("quartz-ansi", "nord", "gruvbox"):
        assert name in out
    assert out.count("quartz-ansi") >= 1
    assert "textual-dark" in theme_names()


def test_an_unknown_theme_is_rejected_with_the_available_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    assert _handle_slash_command(rt, "/theme nosuchtheme") is False
    out = captured_output.getvalue()
    assert "Unknown theme" in out
    assert "quartz-ansi" in out
    assert not (tmp_path / "config.json").exists()


def test_a_named_theme_applies_live_and_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    del captured_output
    from quartz.tui import command_modals

    rt = _make_interactive_rt(tmp_path, monkeypatch)
    applied: list[str] = []
    dock = SimpleNamespace(theme="quartz-ansi", apply_theme=applied.append)
    monkeypatch.setattr(command_modals, "get_active_dock", lambda: dock)

    assert _handle_slash_command(rt, "/theme gruvbox") is False
    assert applied == ["gruvbox"]
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["theme"] == "gruvbox"


def test_jobs_opens_the_activity_screen_when_the_dock_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.tui import command_modals
    from quartz.tui.activity_screen import ActivityScreen

    rt = _make_interactive_rt(tmp_path, monkeypatch)
    rt.kernel.running_bash_jobs.return_value = [  # type: ignore[attr-defined]
        {"pid": 1234, "command": "uv run pytest", "elapsed_s": 12.0, "kind": "bash"}
    ]
    shown: list[ActivityScreen] = []
    dock = SimpleNamespace(
        is_running=True,
        run_screen=shown.append,
        _refresh_bg_count=lambda: None,
    )
    monkeypatch.setattr(command_modals, "get_active_dock", lambda: dock)

    assert _handle_slash_command(rt, "/jobs") is False
    assert len(shown) == 1
    assert isinstance(shown[0], ActivityScreen)


def test_interactive_mcp_adds_and_toggles_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    cfg = tmp_path / "mcp.json"
    monkeypatch.setenv("MCP_CONFIG", str(cfg))
    rt = _make_interactive_rt(tmp_path, monkeypatch)

    picks = iter(["__add__", "http", "srv:exa", "toggle", None])
    prompts = iter(["exa", "https://mcp.exa.ai/mcp", ""])

    monkeypatch.setattr(commands, "_pick_option", lambda *a, **kw: next(picks))
    monkeypatch.setattr(commands, "_prompt_input", lambda *a, **kw: next(prompts))

    assert _handle_slash_command(rt, "/mcp") is False
    out = captured_output.getvalue()
    assert "Saved MCP server 'exa'" in out
    assert "Disabled MCP server(s): exa" in out
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["mcpServers"]["exa"]["url"] == "https://mcp.exa.ai/mcp"
    assert saved["mcpServers"]["exa"]["enabled"] is False
