"""Modal screens and the command palette.

Merged from `test_activity_screen.py`, `test_mcp_screen.py`, `test_settings_screen.py`, `test_command_palette.py`, `test_palette.py`.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import screen_host
from rich.color import Color
from rich.style import Style
from textual.app import App
from textual.theme import BUILTIN_THEMES
from textual.widgets import DataTable, Input, OptionList, RichLog, Static

from quartz.core.commands import COMMAND_REGISTRY
from quartz.mcp.config import load_raw_mcp_config
from quartz.settings import DEFAULT_THEME, Settings, save_settings
from quartz.tui.activity_screen import ActivityScreen, tail_body
from quartz.tui.command_palette import SlashCommandProvider
from quartz.tui.mcp_screen import McpAddScreen, McpScreen
from quartz.tui.model_picker import ModelPicker
from quartz.tui.palette import (
    ANSI_PALETTE,
    _rich_color,
    apply_theme,
    palette_for,
    register_themes,
    resolve_theme_name,
    rich_theme,
    set_active_palette,
    theme_names,
    uses_terminal_palette,
)
from quartz.tui.settings_screen import SettingsScreen
from quartz.tui.textual_modals import ThemePicker

# --- from test_activity_screen.py ---

class _Kernel:
    def __init__(self, jobs: list[dict[str, Any]], tails: dict[int, str] | None = None) -> None:
        self.jobs = [dict(job) for job in jobs]
        self.tails = tails or {}
        self.killed: list[int] = []

    def running_bash_jobs(self) -> list[dict[str, Any]]:
        return [dict(job) for job in self.jobs]

    def bash_tail(self, pid: int, lines: int = 200) -> tuple[bool, str]:
        del lines
        return True, self.tails.get(pid, "")

    def kill_bash(self, pid: int) -> bool:
        self.killed.append(pid)
        self.jobs = [job for job in self.jobs if job["pid"] != pid]
        return True


def _jobs() -> list[dict[str, Any]]:
    return [
        {"pid": 11, "command": "pytest -q", "elapsed_s": 12.0, "kind": "bash"},
        {"pid": 22, "command": "quartz -p 'summarise docs'", "elapsed_s": 3.0, "kind": "subagent"},
    ]


def _screen(jobs: list[dict[str, Any]], tails: dict[int, str] | None = None) -> tuple[ActivityScreen, _Kernel]:
    kernel = _Kernel(jobs, tails)
    return ActivityScreen(SimpleNamespace(kernel=kernel)), kernel  # type: ignore[arg-type]


def test_tail_body_accepts_the_kernel_tuple_and_plain_text() -> None:
    assert tail_body((True, "line")) == "line"
    assert tail_body((False, "line")) == ""
    assert tail_body("line") == "line"
    assert tail_body(None) == ""


async def test_activity_lists_all_jobs_and_tails_the_first() -> None:
    screen, _kernel = _screen(_jobs(), {11: "test output"})
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        table = screen.query_one(DataTable)
        assert table.row_count == 2
        assert str(table.get_cell_at((0, 0))) == "11"
        assert str(table.get_cell_at((0, 1))) == "bash"
        assert str(table.get_cell_at((1, 0))) == "22"
        assert str(table.get_cell_at((1, 1))) == "worker"
        tail = screen.query_one(RichLog)
        assert "test output" in "\n".join(str(line) for line in tail.lines)


async def test_k_kills_the_highlighted_job_and_shows_inline_status() -> None:
    screen, kernel = _screen(_jobs())
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press("k")
        await pilot.pause()
        assert kernel.killed == [11]
        assert screen.query_one(DataTable).row_count == 1
        assert "Killed job pid 11" in str(screen.query_one("#activity-status", Static).render())


async def test_escape_closes_the_screen_test_settings_screen() -> None:
    screen, _kernel = _screen(_jobs())
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, ActivityScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, ActivityScreen)


async def test_the_title_counts_in_english() -> None:
    screen, _kernel = _screen(_jobs())
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert "2 running" in str(screen.query_one("#activity-title", Static).render())


async def test_the_screen_fills_the_inline_region_test_settings_screen(tmp_path: Path) -> None:
    """Inline mode asks the screen how tall it is; zero means it draws nothing."""
    from textual.geometry import Size

    screen, _kernel = _screen(_jobs())
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        height = screen._get_inline_height(Size(100, 30))
        assert height > 0
        for selector in (
            "#activity-title",
            "#jobs",
            "#tail",
            "#activity-hint",
            "#dialog",
        ):
            region = screen.query_one(selector).region
            assert region.y + region.height <= height, selector


async def test_the_hint_survives_a_short_terminal() -> None:
    """The hint (`k Kill` included) must survive a short terminal in inline mode."""
    screen, _kernel = _screen(_jobs())
    app = screen_host(screen)
    async with app.run_test(size=(120, 22)) as pilot:
        await pilot.pause()
        await pilot.pause()
        hint = screen.query_one("#activity-hint")
        assert any(widget is hint for widget in screen._compositor.visible_widgets)
        strips = screen._compositor.render_strips()
        joined = "\n".join("".join(seg.text for seg in strip) for strip in strips)
        assert "k Kill" in joined


async def test_the_hint_keeps_a_visible_colour_in_the_ansi_themes() -> None:
    """`ansi_default 50%` cannot composite over the terminal palette.

    Textual's ANSI themes default `text-muted` to that token, so every hint
    (`k kill` included) rendered as plain default-on-default text. The Quartz
    ANSI themes pin muted text to a real ANSI colour instead.
    """
    from quartz.settings import DEFAULT_THEME
    from quartz.tui.palette import QUARTZ_THEMES

    for theme in QUARTZ_THEMES:
        if theme.name not in {DEFAULT_THEME, f"{DEFAULT_THEME}-light"}:
            continue
        variables = theme.to_color_system().generate()
        assert variables["text-muted"].startswith("ansi_")
        assert "50%" not in variables["text-muted"]


# --- from test_mcp_screen.py ---

def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, servers: dict) -> Path:
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    monkeypatch.setenv("MCP_CONFIG", str(cfg))
    return cfg


def _rt_test_settings_screen() -> SimpleNamespace:
    return SimpleNamespace(
        cwd=Path("/tmp"),
        system_prompt="",
        kernel=SimpleNamespace(close_mcp_sessions=lambda: None),
    )


async def test_servers_are_listed_with_their_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(
        tmp_path,
        monkeypatch,
        {
            "alpha": {"command": "npx", "args": ["-y", "alpha"]},
            "beta": {"url": "https://example.test/mcp", "enabled": False},
        },
    )
    screen = McpScreen(_rt_test_settings_screen())  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        rendered = str(screen.query_one("#servers", Static).render())
        assert "alpha" in rendered
        assert "enabled" in rendered
        assert "beta" in rendered
        assert "disabled" in rendered
        assert "stdio:" not in rendered
        assert "http:" not in rendered
        assert "example.test" not in rendered


async def test_toggle_disables_the_highlighted_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch, {"alpha": {"command": "npx"}})
    screen = McpScreen(_rt_test_settings_screen())  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press("right")
        await pilot.pause()
        assert load_raw_mcp_config(cfg)["alpha"]["enabled"] is False
        assert "disabled" in str(screen.query_one("#servers", Static).render())


async def test_remove_deletes_the_highlighted_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch, {"alpha": {"command": "npx"}})
    screen = McpScreen(_rt_test_settings_screen())  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()
        assert "alpha" not in load_raw_mcp_config(cfg)
        assert "No MCP servers" in str(screen.query_one("#servers", Static).render())


async def test_add_pushes_a_form_and_saves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _config(tmp_path, monkeypatch, {})
    screen = McpScreen(_rt_test_settings_screen())  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        assert isinstance(app.screen, McpAddScreen)
        form = app.screen
        form.query_one("#name", Input).value = "srv2"
        form.query_one("#target", Input).value = "npx -y thing"
        await pilot.press("enter")
        await pilot.pause()
        saved = load_raw_mcp_config(cfg)
        assert saved["srv2"]["command"] == "npx"
        assert saved["srv2"]["args"] == ["-y", "thing"]
        assert "srv2" in str(screen.query_one("#servers", Static).render())


async def test_mcp_add_screen_toggles_transport_inline_and_saves_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch, {})
    screen = McpScreen(_rt_test_settings_screen())  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        assert isinstance(app.screen, McpAddScreen)
        form = app.screen
        form.query_one("#name", Input).value = "remote"
        await pilot.press("down")  # move to Transport
        await pilot.press("right")  # toggle stdio -> http
        await pilot.pause()
        assert "URL" in str(form.query_one("#label-target", Static).render())
        assert "Header" in str(form.query_one("#label-kv", Static).render())
        await pilot.press("down")  # move to URL
        form.query_one("#target", Input).value = "https://example.test/mcp"
        form.query_one("#kv", Input).value = "Authorization=Bearer tok"
        await pilot.press("enter")
        await pilot.pause()
        saved = load_raw_mcp_config(cfg)
        assert saved["remote"]["url"] == "https://example.test/mcp"
        assert saved["remote"]["headers"] == {"Authorization": "Bearer tok"}


async def test_the_form_requires_a_name_and_a_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, {})
    screen = McpScreen(_rt_test_settings_screen())  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        form = app.screen
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, McpAddScreen)
        assert "Name cannot be empty" in str(form.query_one("#form-status").render())


# --- from test_settings_screen.py ---

def _rt() -> SimpleNamespace:
    return SimpleNamespace(
        compact_reserve_tokens=16_384,
        keep_recent_tokens=32_000,
        progress_every=5,
        notifications=True,
        headless=False,
    )


def _store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg = tmp_path / "config.json"
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(cfg))
    return cfg


async def test_fields_show_the_current_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _store(tmp_path, monkeypatch)
    screen = SettingsScreen(_rt())  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        rendered = str(screen.query_one("#settings-list", Static).render())
        assert "16,384" in rendered
        assert "32,000" in rendered
        assert "5" in rendered
        assert "on" in rendered


async def test_submitting_a_field_persists_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _store(tmp_path, monkeypatch)
    rt = _rt()
    screen = SettingsScreen(rt)  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        # Filter to Reserve Tokens, open inline edit, enter 4096
        screen.query_one("#settings-search", Input).value = "reserve"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        edit = screen.query_one("#edit-input", Input)
        edit.value = "4096"
        await pilot.press("enter")
        await pilot.pause()
        assert rt.compact_reserve_tokens == 4096
        assert json.loads(cfg.read_text())["compact_reserve_tokens"] == 4096
        assert "Saved" in str(screen.query_one("#settings-status", Static).render())


async def test_invalid_value_is_rejected_and_the_field_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path, monkeypatch)
    rt = _rt()
    screen = SettingsScreen(rt)  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        screen.query_one("#settings-search", Input).value = "reserve"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        edit = screen.query_one("#edit-input", Input)
        edit.value = "10"
        await pilot.press("enter")
        await pilot.pause()
        assert rt.compact_reserve_tokens == 16_384
        assert "16,384" in str(screen.query_one("#settings-list", Static).render())
        assert "Invalid" in str(screen.query_one("#settings-status", Static).render())


async def test_the_notifications_toggle_saves_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _store(tmp_path, monkeypatch)
    rt = _rt()
    screen = SettingsScreen(rt)  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press("down")  # Theme -> Agents Profile
        await pilot.press("down")  # Agents Profile -> Notifications
        await pilot.press("right")
        await pilot.pause()
        assert rt.notifications is False
        assert json.loads(cfg.read_text())["notifications"] is False


async def test_cycling_theme_applies_and_persists_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _store(tmp_path, monkeypatch)
    screen = SettingsScreen(_rt())  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        names = theme_names()
        expected = names[(names.index(app.theme) + 1) % len(names)]
        await pilot.press("right")  # Theme is row 0
        await pilot.pause()
        assert app.theme == expected
        assert json.loads(cfg.read_text())["theme"] == expected


async def test_escape_clears_search_then_closes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _store(tmp_path, monkeypatch)
    screen = SettingsScreen(_rt())  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        screen.query_one("#settings-search", Input).value = "theme"
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        assert screen.query_one("#settings-search", Input).value == ""
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, SettingsScreen)


async def test_model_picker_cycles_effort_with_arrows() -> None:
    result_box: list[Any] = []

    class Host(App[None]):
        def on_mount(self) -> None:
            register_themes(self)
            self.theme = DEFAULT_THEME
            self.push_screen(
                ModelPicker(
                    "Model (OpenRouter)",
                    ["model-a", "model-b"],
                    efforts_for=lambda m: ["low", "medium", "high"],
                    default_effort_for=lambda m: "medium",
                    current_model="model-a",
                ),
                callback=result_box.append,
            )

    app = Host()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press("down")   # select model-b
        await pilot.press("right")  # medium -> high
        await pilot.press("enter")
        await pilot.pause()
    assert result_box == [("model-b", "high")]


async def test_opening_the_screen_does_not_persist_the_theme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Building the Select fires Changed with the app's theme; that is not a choice."""
    cfg = _store(tmp_path, monkeypatch)
    screen = SettingsScreen(_rt())  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
    assert not cfg.exists()


async def test_the_screen_fills_the_inline_region(tmp_path: Path) -> None:
    """Inline mode asks the screen how tall it is; zero means it draws nothing.

    Textual's `Screen:inline { height: auto }` wins over a screen's own height, so
    the screen must size itself from content the way the pickers do.
    """
    from textual.geometry import Size

    screen = SettingsScreen(_rt())  # type: ignore[arg-type]
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert screen._get_inline_height(Size(100, 30)) > 0


# --- from test_command_palette.py ---

class _Host_test_palette(App[None]):
    pass


async def test_discovery_lists_every_command() -> None:
    app = _Host_test_palette()
    async with app.run_test():
        provider = SlashCommandProvider(app.screen)
        discovered = [hit async for hit in provider.discover()]
    names = {hit.text for hit in discovered}
    assert {cmd.name for cmd in COMMAND_REGISTRY.list_commands()} == names


async def test_search_matches_a_command_by_name() -> None:
    app = _Host_test_palette()
    async with app.run_test():
        provider = SlashCommandProvider(app.screen)
        hits = [hit async for hit in provider.search("them")]
    # The matcher also returns weaker matches; the exact one has to score highest.
    best = max(hits, key=lambda hit: hit.score)
    assert best.text == "/theme"
    assert best.help == COMMAND_REGISTRY.get("/theme").description  # type: ignore[union-attr]


async def test_search_matches_a_command_by_description() -> None:
    app = _Host_test_palette()
    async with app.run_test():
        provider = SlashCommandProvider(app.screen)
        hits = [hit async for hit in provider.search("background")]
    assert any(hit.text == "/jobs" for hit in hits)


async def test_an_unknown_query_matches_nothing() -> None:
    app = _Host_test_palette()
    async with app.run_test():
        provider = SlashCommandProvider(app.screen)
        hits = [hit async for hit in provider.search("zzzznope")]
    assert hits == []


# --- from test_palette.py ---

def test_the_default_palette_keeps_terminal_colours() -> None:
    assert palette_for(None) == ANSI_PALETTE
    assert ANSI_PALETTE.accent == Style(color="cyan", bold=True)
    assert ANSI_PALETTE.muted == Style(dim=True)


def test_palette_reads_the_active_theme_variables() -> None:
    theme = BUILTIN_THEMES["nord"]
    variables = theme.to_color_system().generate()
    palette = palette_for(theme)
    assert palette.accent.color == Color.parse(variables["accent"])
    assert palette.success.color == Color.parse(variables["success"])
    assert palette.accent.bold


@pytest.mark.parametrize(
    ("variable", "expected"),
    [
        ("ansi_blue", "blue"),
        ("ansi_default 50%", None),
        ("default", None),
        ("#123456", "#123456"),
        (None, None),
    ],
)
def test_ansi_tokens_unwrap_for_rich(variable: str | None, expected: str | None) -> None:
    assert _rich_color(variable) == expected


def test_theme_names_put_quartz_first_and_include_every_builtin() -> None:
    names = theme_names()
    assert names[:2] == [DEFAULT_THEME, f"{DEFAULT_THEME}-light"]
    assert set(BUILTIN_THEMES).issubset(names)


def test_env_var_wins_over_the_saved_preference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    save_settings(Settings(theme="nord"))
    monkeypatch.delenv("QUARTZ_THEME", raising=False)
    assert resolve_theme_name() == "nord"

    monkeypatch.setenv("QUARTZ_THEME", "dracula")
    assert resolve_theme_name() == "dracula"

    # A typo in a script falls back to the default, not to the saved value.
    monkeypatch.setenv("QUARTZ_THEME", "not-a-theme")
    assert resolve_theme_name() == DEFAULT_THEME


class _Host(App[None]):
    def on_mount(self) -> None:
        register_themes(self)


async def test_apply_theme_ignores_unknown_names() -> None:
    app = _Host()
    async with app.run_test():
        assert apply_theme(app, "nord") == "nord"
        assert apply_theme(app, "nope") == DEFAULT_THEME


async def test_theme_picker_previews_live_and_esc_reverts() -> None:
    class Host(App[None]):
        def on_mount(self) -> None:
            register_themes(self)
            self.theme = DEFAULT_THEME
            self.push_screen(ThemePicker(DEFAULT_THEME))

    app = Host()
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down")
        await pilot.pause()
        assert app.theme == theme_names()[1]
        await pilot.press("escape")
        await pilot.pause()
    assert app.theme == DEFAULT_THEME


async def test_theme_picker_enter_keeps_the_preview() -> None:
    class Host(App[None]):
        def on_mount(self) -> None:
            register_themes(self)
            self.theme = DEFAULT_THEME
            self.push_screen(ThemePicker(DEFAULT_THEME))

    app = Host()
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
    assert app.theme == theme_names()[1]


def test_only_ansi_themes_follow_the_terminal() -> None:
    assert uses_terminal_palette("quartz-ansi")
    assert uses_terminal_palette("quartz-ansi-light")
    assert uses_terminal_palette("ansi-dark")
    assert not uses_terminal_palette("nord")
    assert not uses_terminal_palette("textual-dark")
    assert not uses_terminal_palette("nope")


async def test_the_picker_marks_which_themes_follow_the_terminal() -> None:
    class Host(App[None]):
        def on_mount(self) -> None:
            register_themes(self)
            self.theme = DEFAULT_THEME
            self.push_screen(ThemePicker(DEFAULT_THEME))

    app = Host()
    async with app.run_test() as pilot:
        await pilot.pause()
        rendered = str(app.screen.query_one("#dialog-options", Static).render())
        lines = {line.lstrip("> ").split()[0]: line for line in rendered.splitlines() if line.strip()}
    assert "terminal palette" in lines["quartz-ansi"]
    assert "terminal palette" in lines["ansi-dark"]
    assert "terminal palette" not in lines["nord"]


async def test_option_picker_renders_flat_chevron_and_status_column() -> None:
    from quartz.tui.textual_modals import OptionPicker

    picked: list[str | None] = []
    screen = OptionPicker(
        "Log in to Provider",
        [
            ("openrouter", "OpenRouter (API Key)", "logged in · api key"),
            ("openai", "OpenAI (API Key)", "not configured · api key"),
        ],
        current="openai",
    )

    class Host(App[None]):
        def on_mount(self) -> None:
            self.push_screen(screen, callback=picked.append)

    app = Host()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        rendered = str(screen.query_one("#dialog-options", Static).render())
        assert "> OpenAI (API Key)" in rendered
        assert "logged in · api key" in rendered
        assert "not configured · api key" in rendered
        await pilot.press("up")
        await pilot.press("enter")
        await pilot.pause()
    assert picked == ["openrouter"]


async def test_form_prompt_collects_custom_provider_url_and_api_key() -> None:
    from quartz.tui.form_prompt import FormField, FormPrompt

    submitted: list[dict[str, str] | None] = []
    screen = FormPrompt(
        "Log in to Custom OpenAI-Compatible",
        [
            FormField("base_url", "Base URL", default="https://api.example.com/v1"),
            FormField("api_key", "API key", secret=True),
        ],
    )

    class Host(App[None]):
        def on_mount(self) -> None:
            self.push_screen(screen, callback=submitted.append)

    app = Host()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        # Pressing enter on Base URL advances to empty required API key
        await pilot.press("enter")
        await pilot.pause()
        assert submitted == []
        # Pressing enter on empty API key shows validation error
        await pilot.press("enter")
        await pilot.pause()
        assert "API key cannot be empty" in str(screen.query_one("#form-status", Static).render())
        screen.query_one("#field-api_key", Input).value = "sk-test-123"
        await pilot.press("enter")
        await pilot.pause()
    assert submitted == [{"base_url": "https://api.example.com/v1", "api_key": "sk-test-123"}]


def test_rich_theme_maps_the_names_the_renderers_use() -> None:
    from textual.theme import BUILTIN_THEMES

    palette = palette_for(BUILTIN_THEMES["nord"])
    theme = rich_theme(palette)
    assert theme.styles["cyan"].color == palette.accent.color
    assert theme.styles["green"].color == palette.success.color
    assert theme.styles["red"].color == palette.error.color


def test_rich_theme_inline_code_has_no_background() -> None:
    """Inline code must not inherit Rich's bold-cyan-on-black default."""
    for palette in (ANSI_PALETTE, palette_for(BUILTIN_THEMES["nord"])):
        style = rich_theme(palette).styles["markdown.code"]
        assert style.bgcolor is None
        assert style.bold
        assert style.color == palette.accent.color


def test_markdown_inline_code_renders_in_accent_without_fill() -> None:
    import io

    from rich.console import Console
    from rich.markdown import Markdown

    from quartz.tui.render import render_markdown_block
    from quartz.tui.textual_output import render_to_ansi

    palette = palette_for(BUILTIN_THEMES["nord"])
    set_active_palette(palette)

    target = Console(file=io.StringIO(), width=80, force_terminal=True, color_system="truecolor")
    text = render_markdown_block(target, "commit `2976ba5`")
    assert text is not None
    code_spans = [s for s in text.spans if text.plain[s.start : s.end] == "2976ba5"]
    assert code_spans
    for span in code_spans:
        style = span.style
        assert isinstance(style, Style)
        assert style.bgcolor is None
        assert style.color == palette.accent.color
        assert style.bold

    out = render_to_ansi(Markdown("commit `2976ba5`"), width=40)
    assert ";40m" not in out
    assert "48;2;0;0;0" not in out
    rgb = palette.accent.color.get_truecolor()
    assert f"38;2;{rgb.red};{rgb.green};{rgb.blue}" in out


def test_transcript_markup_follows_the_active_palette() -> None:
    from textual.theme import BUILTIN_THEMES

    from quartz.tui.textual_output import render_to_ansi

    palette = palette_for(BUILTIN_THEMES["nord"])
    set_active_palette(palette)
    out = render_to_ansi("[cyan]x[/cyan]", width=10)
    rgb = palette.accent.color.get_truecolor()
    assert f"38;2;{rgb.red};{rgb.green};{rgb.blue}" in out


def test_ansi_palette_keeps_terminal_colour_names() -> None:
    from quartz.tui.textual_output import render_to_ansi

    assert "\x1b[36m" in render_to_ansi("[cyan]x[/cyan]", width=10)


# --- /continue picker: visible cursor, full navigation, title-first rows ---

def test_ansi_blurred_cursor_is_visible() -> None:
    """The unfocused-list highlight must not collapse to default-on-default."""
    from quartz.tui.palette import QUARTZ_THEMES

    for theme in QUARTZ_THEMES:
        variables = theme.to_color_system().generate()
        assert variables["block-cursor-blurred-background"] != "ansi_default"
        assert variables["block-cursor-blurred-foreground"] != "ansi_default"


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


async def test_searchable_picker_navigation_is_visible_and_complete() -> None:
    from quartz.tui.textual_modals import SearchablePicker

    options = [(f"id{i}", f"Session number {i}") for i in range(5)]
    details = {value: f"detail for {value}" for value, _ in options}
    screen = SearchablePicker(
        "Select a session",
        options,
        current="id1",
        allow_custom=False,
        search_texts={"id3": "hidden last prompt"},
        details=details,
    )
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.pause()
        option_list = screen.query_one("#dialog-options", OptionList)
        detail = screen.query_one("#dialog-detail", Static)
        assert option_list.highlighted == 1
        assert "detail for id1" in str(detail.render())
        assert option_list.has_focus is False  # search Input holds focus while navigating

        for key in ("down", "down", "up", "home", "end"):
            await pilot.press(key)
            await pilot.pause()
        assert option_list.highlighted == 4
        assert "detail for id4" in str(detail.render())

        # The highlighted row must render visibly (background or bold), not default-on-default.
        strips = screen._compositor.render_strips()
        highlighted_styles = [
            seg.style
            for strip in strips
            for seg in strip
            if "Session number 4" in seg.text and seg.style is not None
        ]
        assert highlighted_styles
        style = highlighted_styles[0]
        assert style.bgcolor is not None or style.bold

        await pilot.press("home")
        await pilot.pause()
        assert option_list.highlighted == 0
        await pilot.press("pagedown")
        await pilot.pause()
        assert option_list.highlighted == 4
        await pilot.press("pageup")
        await pilot.pause()
        assert option_list.highlighted == 0


async def test_searchable_picker_searches_hidden_text_and_id() -> None:
    from quartz.tui.textual_modals import SearchablePicker

    options = [("id-a", "Alpha session"), ("id-b", "Beta session")]
    screen = SearchablePicker(
        "Select a session",
        options,
        allow_custom=False,
        search_texts={"id-a": "secret last prompt"},
    )
    app = screen_host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        field = screen.query_one("#dialog-filter", Input)
        field.value = "secret last"
        await pilot.pause()
        assert screen._matches == [("id-a", "Alpha session")]
        field.value = "id-b"
        await pilot.pause()
        assert screen._matches == [("id-b", "Beta session")]
