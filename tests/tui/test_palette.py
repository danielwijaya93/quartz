"""Theme resolution and the transcript palette derived from it."""

from __future__ import annotations

from pathlib import Path

import pytest
from rich.color import Color
from rich.style import Style
from textual.app import App
from textual.theme import BUILTIN_THEMES
from textual.widgets import OptionList

from quartz.settings import DEFAULT_THEME, Settings, save_settings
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
from quartz.tui.textual_modals import ThemePicker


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
        options = app.screen.query_one(OptionList)
        options.action_cursor_down()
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
        app.screen.query_one(OptionList).action_cursor_down()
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
        options = app.screen.query_one(OptionList)
        labels = {
            str(options.get_option_at_index(i).id): str(options.get_option_at_index(i).prompt)
            for i in range(len(theme_names()))
        }
    assert "terminal palette" in labels["quartz-ansi"]
    assert "terminal palette" in labels["ansi-dark"]
    assert "terminal palette" not in labels["nord"]


def test_rich_theme_maps_the_names_the_renderers_use() -> None:
    from textual.theme import BUILTIN_THEMES

    palette = palette_for(BUILTIN_THEMES["nord"])
    theme = rich_theme(palette)
    assert theme.styles["cyan"].color == palette.accent.color
    assert theme.styles["green"].color == palette.success.color
    assert theme.styles["red"].color == palette.error.color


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

