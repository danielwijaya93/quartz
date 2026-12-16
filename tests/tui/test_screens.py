"""Tests for native screens, pickers, command palette, and palette themes."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.markdown import Markdown

from quartz.core.background import normalize_tail_body
from quartz.settings import DEFAULT_THEME
from quartz.tui.native_keys import KeyEvent
from quartz.tui.native_modals import (
    FormField,
    NativeOptionPicker,
    NativeSearchablePicker,
    NativeThemePicker,
)
from quartz.tui.native_pickers import NativeCommandPalette, NativeFormPrompt, NativeModelPicker
from quartz.tui.native_renderer import render_to_ansi
from quartz.tui.native_screens import NativeActivityScreen, NativeMcpScreen, NativeSettingsScreen
from quartz.tui.palette import (
    ANSI_PALETTE,
    THEME_NAMES,
    active_palette,
    palette_for_name,
    resolve_theme_name,
    rich_theme,
    set_active_palette,
    theme_names,
    uses_terminal_palette,
)


class _Kernel:
    def __init__(
        self,
        jobs: list[dict[str, Any]],
        tails: dict[int, str] | None = None,
        finished: list[dict[str, Any]] | None = None,
    ) -> None:
        self.jobs = [dict(job) for job in jobs]
        self.finished = [dict(job) for job in (finished or [])]
        self.tails = tails or {}
        self.killed: list[int] = []

    def running_bash_jobs(self) -> list[dict[str, Any]]:
        return [dict(job) for job in self.jobs]

    def all_bash_jobs(self, *, finished_limit: int = 20) -> list[dict[str, Any]]:
        return [*self.running_bash_jobs(), *(dict(job) for job in self.finished[:finished_limit])]

    def bash_tail(self, pid: int, lines: int = 200) -> tuple[bool, str]:
        del lines
        return True, self.tails.get(pid, "")

    def bash_output(self, pid: int) -> tuple[bool, str]:
        return True, self.tails.get(pid, "")

    def kill_bash(self, pid: int) -> bool:
        self.killed.append(pid)
        self.jobs = [job for job in self.jobs if job["pid"] != pid]
        return True


def _rt(tmp_path: Path, kernel: Any = None) -> Any:
    return SimpleNamespace(
        cwd=tmp_path,
        kernel=kernel or _Kernel([]),
        model="gpt-5",
        effort="medium",
        notifications=True,
        compact_reserve_tokens=16384,
        keep_recent_tokens=20000,
        progress_every=3,
        headless=False,
    )


# --- Activity screen -----------------------------------------------------


def test_tail_body_accepts_the_kernel_tuple_and_plain_text() -> None:
    assert normalize_tail_body((True, "line1\nline2")) == "line1\nline2"
    assert normalize_tail_body((False, "nope")) == ""
    assert normalize_tail_body("plain") == "plain"


def test_activity_lists_jobs_tails_and_kills(tmp_path: Path) -> None:
    kernel = _Kernel(
        [{"pid": 101, "command": "pytest -q", "elapsed_s": 5.0}],
        tails={101: "passed 10 tests"},
    )
    screen = NativeActivityScreen(_rt(tmp_path, kernel))
    lines, _ = screen.render(90)
    joined = "\n".join(lines)
    assert "101" in joined
    assert "passed 10 tests" in joined

    screen.handle_event(KeyEvent("k"))
    assert kernel.killed == [101]
    screen.handle_event(KeyEvent("escape"))
    assert screen._done


def test_activity_detail_view_scrolls_follows_and_hides_finished_in_list(tmp_path: Path) -> None:
    multiline_cmd = "set -e\nfor id in a b; do\n  python run_eval.py \"$id\"\ndone"
    output = "\n".join(f"line-{i:02d}" for i in range(1, 45))
    kernel = _Kernel(
        [
            {
                "pid": 202,
                "command": multiline_cmd,
                "elapsed_s": 65.0,
                "started_at": 1_765_840_000.0,
                "kind": "bash",
                "status": "running",
                "cwd": "/tmp/work",
            }
        ],
        tails={202: output, 199: "done ok"},
        finished=[
            {
                "pid": 199,
                "command": "pytest -q",
                "elapsed_s": 3.2,
                "duration": 3.2,
                "started_at": 1_765_839_900.0,
                "kind": "bash",
                "status": "done",
                "exit_code": 0,
            }
        ],
    )
    screen = NativeActivityScreen(_rt(tmp_path, kernel))

    # List view shows only running jobs (not past finished ones).
    list_text = "\n".join(screen.render(100)[0])
    assert "1 running" in list_text
    assert "run_eval.py" in list_text
    assert "199" not in list_text

    # Enter opens Task Details, pinned to bottom (following) for running jobs.
    screen.handle_event(KeyEvent("enter"))
    bottom_text = "\n".join(screen.render(100)[0])
    assert "Task Details" in bottom_text
    assert "line-44" in bottom_text
    assert "following" in bottom_text

    # ctrl+home jumps to top, showing full multiline Command + metadata and pausing follow.
    screen.handle_event(KeyEvent("ctrl+home"))
    top_text = "\n".join(screen.render(100)[0])
    assert "Command:" in top_text
    assert "python run_eval.py" in top_text
    assert "● running" in top_text
    assert "202" in top_text
    assert "/tmp/work" in top_text
    assert "following" not in top_text

    # pagedown advances, ctrl+end returns to bottom and re-engages follow.
    screen.handle_event(KeyEvent("pagedown"))
    assert screen._scroll > 0
    screen.handle_event(KeyEvent("ctrl+end"))
    assert screen._follow is True
    assert "line-44" in "\n".join(screen.render(100)[0])

    # If the inspected job finishes mid-view, details update its status cleanly.
    kernel.jobs = []
    kernel.finished.insert(
        0,
        {
            "pid": 202,
            "command": multiline_cmd,
            "elapsed_s": 70.0,
            "duration": 70.0,
            "started_at": 1_765_840_000.0,
            "kind": "bash",
            "status": "done",
            "exit_code": 0,
        },
    )
    screen._refresh()
    screen.handle_event(KeyEvent("ctrl+home"))
    assert "✓ exited (0)" in "\n".join(screen.render(100)[0])

    # esc returns to list (does not close modal).
    screen.handle_event(KeyEvent("escape"))
    assert not screen._done
    assert screen._detail_pid is None
    assert "No running background jobs." in "\n".join(screen.render(100)[0])


# --- MCP screen ----------------------------------------------------------


def test_mcp_screen_lists_toggles_removes_and_adds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "mcp.json"
    monkeypatch.setenv("MCP_CONFIG", str(config))
    from quartz.core.commands.mcp_cmds import save_mcp_server

    save_mcp_server("alpha", {"command": "echo", "args": ["hi"]})
    rt = _rt(tmp_path)
    screen = NativeMcpScreen(rt)
    lines, _ = screen.render(80)
    assert any("alpha" in line and "enabled" in line for line in lines)

    # Toggle disable
    screen.handle_event(KeyEvent("enter"))
    lines, _ = screen.render(80)
    assert any("alpha" in line and "disabled" in line for line in lines)

    # Remove
    screen.handle_event(KeyEvent("d"))
    lines, _ = screen.render(80)
    assert any("No MCP servers" in line for line in lines)

    # Add HTTP server inline
    screen.handle_event(KeyEvent("a"))
    for ch in "srv":
        screen.handle_event(KeyEvent(ch, text=ch))
    screen.handle_event(KeyEvent("down"))
    screen.handle_event(KeyEvent("right"))  # stdio -> http
    screen.handle_event(KeyEvent("down"))
    for ch in "https://example.test/mcp":
        screen.handle_event(KeyEvent(ch, text=ch))
    screen.handle_event(KeyEvent("down"))
    screen.handle_event(KeyEvent("enter"))
    lines, _ = screen.render(80)
    assert any("srv" in line and "http" in line for line in lines)


# --- Settings screen -----------------------------------------------------


def test_settings_screen_cycles_edits_and_escapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "settings.json"))
    rt = _rt(tmp_path)
    screen = NativeSettingsScreen(rt)
    lines, _ = screen.render(90)
    assert any("Theme" in line for line in lines)

    # Search narrows list, Esc clears search before closing
    for ch in "notif":
        screen.handle_event(KeyEvent(ch, text=ch))
    assert len(screen._visible) == 1
    screen.handle_event(KeyEvent("enter"))  # toggles notifications on -> off
    assert rt.notifications is False
    screen.handle_event(KeyEvent("escape"))
    assert not screen._done
    assert screen._search.text == ""
    screen.handle_event(KeyEvent("escape"))
    assert screen._done


def test_settings_screen_efficient_toggle_uses_own_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.settings import load_settings

    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "settings.json"))
    rt = _rt(tmp_path)
    rt.efficient_mode = False
    rt.notifications = True  # opposite state catches hardcoded-notifications toggle bugs
    screen = NativeSettingsScreen(rt)
    lines, _ = screen.render(90)
    assert any("Efficient Mode" in line for line in lines)

    for ch in "effic":
        screen.handle_event(KeyEvent(ch, text=ch))
    assert len(screen._visible) == 1
    assert screen._current_value(screen._visible[0]) == "off"
    screen.handle_event(KeyEvent("enter"))
    assert rt.efficient_mode is True
    assert rt.notifications is True
    assert load_settings().efficient_mode is True
    screen.handle_event(KeyEvent("enter"))
    assert rt.efficient_mode is False
    assert rt.notifications is True


def test_settings_screen_default_model_is_one_picker_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.providers.registry import load_model_config, save_model_config
    from quartz.tui.native_screens import DEFAULT_MODEL_SENTINEL

    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "settings.json"))
    save_model_config("openai", "gpt-4.1", "high")
    rt = _rt(tmp_path)
    rt.provider_name = "deepseek"
    screen = NativeSettingsScreen(rt)

    keys = [item.key for item in screen._visible]
    assert "provider" not in keys and "effort" not in keys
    items = [item for item in screen._visible if item.key == "default_model"]
    assert len(items) == 1
    # Shown as one combined value from the stored default, not the session.
    assert screen._current_value(items[0]) == "openai / gpt-4.1 \u00b7 high"

    screen._cursor = screen._visible.index(items[0])
    screen.handle_event(KeyEvent("enter"))
    assert screen._done and screen._result == DEFAULT_MODEL_SENTINEL
    # Activating the item only opens the picker; nothing saved yet.
    assert load_model_config()["provider"] == "openai"


def test_pick_default_model_writes_one_coherent_triple(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from quartz.providers.registry import load_model_config
    from quartz.tui import command_modals

    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "settings.json"))
    rt = _rt(tmp_path)
    rt.provider_name = "deepseek"
    rt.model = "deepseek-flash"
    rt.effort = "high"
    seen: dict[str, object] = {}

    async def _fake_pick_option(title: str, options: Any, current: Any = None) -> str:
        seen["provider_options"] = [o[0] for o in options]
        return "openai"

    async def _fake_pick_model(
        rt_: Any, provider: str, *, current: Any = None, allow_custom: Any = None
    ) -> tuple[str, str]:
        seen["current"] = current
        seen["allow_custom"] = allow_custom
        return "o4-mini", "low"

    monkeypatch.setattr(command_modals, "is_provider_ready", lambda p: p in ("openai", "deepseek"))
    monkeypatch.setattr(command_modals, "_pick_option", _fake_pick_option)
    monkeypatch.setattr(command_modals, "_pick_model_for_provider", _fake_pick_model)

    asyncio.run(command_modals._pick_default_model(rt))

    assert seen["provider_options"] == ["openai", "deepseek"]
    assert seen["allow_custom"] is False  # selection only: no typing a model name
    assert load_model_config() == {"provider": "openai", "model": "o4-mini", "effort": "low"}
    assert (rt.provider_name, rt.model, rt.effort) == ("deepseek", "deepseek-flash", "high")


# --- Model picker & Command palette --------------------------------------


def test_model_picker_cycles_effort_with_arrows() -> None:
    picker = NativeModelPicker(
        "Model",
        ["gpt-5", "o3"],
        efforts_for=lambda _m: ["low", "medium", "high"],
        default_effort_for=lambda _m: "medium",
        current_model="gpt-5",
    )
    picker.handle_event(KeyEvent("right"))
    picker.handle_event(KeyEvent("enter"))
    assert picker._done and picker._result == ("gpt-5", "high")


def test_command_palette_discovers_and_filters() -> None:
    pal = NativeCommandPalette()
    assert pal._matches
    for ch in "comp":
        pal.handle_event(KeyEvent(ch, text=ch))
    assert any(name == "/compact" for name, _ in pal._matches)
    pal.handle_event(KeyEvent("enter"))
    assert pal._done and pal._result == "/compact"


# --- Palette & theme picker ----------------------------------------------


def test_palette_and_theme_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert ANSI_PALETTE.accent.color is not None
    assert palette_for_name("dracula").accent.color is not None
    names = theme_names()
    assert names[0] == DEFAULT_THEME
    assert "quartz-teal" in names
    assert "quartz-violet" in names
    assert "quartz-rose" in names
    assert "quartz-amber" in names
    assert "quartz-mono" in names
    assert set(names) == THEME_NAMES
    assert uses_terminal_palette(DEFAULT_THEME)
    assert not uses_terminal_palette("quartz-violet")
    assert not uses_terminal_palette("dracula")
    assert palette_for_name("quartz-rose").accent.color != palette_for_name("quartz-teal").accent.color

    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setenv("QUARTZ_THEME", "nord")
    assert resolve_theme_name() == "nord"
    monkeypatch.setenv("QUARTZ_THEME", "not-a-theme")
    assert resolve_theme_name() == DEFAULT_THEME


def test_theme_picker_previews_live_and_esc_reverts() -> None:
    before = active_palette()
    try:
        set_active_palette(palette_for_name(DEFAULT_THEME))
        picker = NativeThemePicker(DEFAULT_THEME)
        picker.handle_event(KeyEvent("end"))
        assert active_palette() == palette_for_name(picker._names[-1])
        picker.handle_event(KeyEvent("escape"))
        assert picker._done and picker._result is None
        assert active_palette() == palette_for_name(DEFAULT_THEME)
    finally:
        set_active_palette(before)


def test_rich_theme_and_markdown_inline_code() -> None:
    theme = rich_theme(palette_for_name("dracula"))
    assert "on " not in str(theme.styles["markdown.code"])
    out = render_to_ansi(Markdown("Use `quartz` now."), width=60)
    assert "quartz" in out


# --- Pickers & session row labels ----------------------------------------


def test_option_searchable_and_form_pickers() -> None:
    opt = NativeOptionPicker("Auth", [("a", "OpenAI", "logged in"), ("b", "Gemini", "not configured")])
    lines, _ = opt.render(80)
    assert any("OpenAI" in line and "logged in" in line for line in lines)

    sp = NativeSearchablePicker(
        "Sessions",
        [("id-1", "Fix login bug"), ("id-2", "Add tests")],
        search_texts={"id-1": "oauth secret token"},
        details={"id-1": "2 turns · 1m ago"},
    )
    for ch in "oauth":
        sp.handle_event(KeyEvent(ch, text=ch))
    assert len(sp._matches) == 1
    sp.handle_event(KeyEvent("enter"))
    assert sp._result == "id-1"

    fp = NativeFormPrompt("Custom", [FormField("url", "Base URL"), FormField("key", "API Key", secret=True)])
    for ch in "https://api.test":
        fp.handle_event(KeyEvent(ch, text=ch))
    fp.handle_event(KeyEvent("down"))
    for ch in "sk-123":
        fp.handle_event(KeyEvent(ch, text=ch))
    fp.handle_event(KeyEvent("enter"))
    assert fp._result == {"url": "https://api.test", "key": "sk-123"}


def test_session_row_labels_are_title_first() -> None:
    from quartz.tui.command_modals import _relative_age, _session_detail_line, _session_row_label

    now = 1_700_000_000.0
    item = {
        "id": "20261209-222131-ce3bde",
        "title": "Fix the continue picker",
        "last_user_preview": "Go for both",
        "message_count": 52,
        "updated_at": "2026-12-10 05:49",
        "updated_at_ts": now - 3 * 3600,
    }
    label = _session_row_label(item, current_id="other", now_ts=now)
    assert label == "Fix the continue picker · 3h · 52 msgs"
    assert "20261209-222131" not in label
    detail = _session_detail_line(item, current_id="other")
    assert detail.startswith("20261209-222131-ce3bde · 2026-12-10 05:49")
    assert "Last: Go for both" in detail

    current = _session_row_label(item, current_id=item["id"], now_ts=now)
    assert current.endswith("(current)")
    named = _session_row_label({**item, "name": "release"}, current_id="other", now_ts=now)
    assert named.startswith("release · ")

    assert _relative_age(now - 30, now_ts=now) == "just now"
    assert _relative_age(now - 30 * 60, now_ts=now) == "30m"
    assert _relative_age(now - 90 * 60, now_ts=now) == "1h"
    assert _relative_age(now - 25 * 3600, now_ts=now) == "Yesterday"
    assert _relative_age(now - 3 * 86400, now_ts=now) == "3d"
