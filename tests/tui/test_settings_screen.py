"""The settings screen: visible fields, immediate validation, live theme."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from textual.app import App
from textual.widgets import Input, Select, Switch

from quartz.tui.settings_screen import SettingsScreen


class _Host(App[None]):
    def __init__(self, screen: SettingsScreen) -> None:
        super().__init__()
        self._screen = screen

    def on_mount(self) -> None:
        self.push_screen(self._screen)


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
    app = _Host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        assert screen.query_one("#reserve", Input).value == "16384"
        assert screen.query_one("#keep", Input).value == "32000"
        assert screen.query_one("#progress", Input).value == "5"
        assert screen.query_one("#notifications", Switch).value is True


async def test_submitting_a_field_persists_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _store(tmp_path, monkeypatch)
    rt = _rt()
    screen = SettingsScreen(rt)  # type: ignore[arg-type]
    app = _Host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        field = screen.query_one("#reserve", Input)
        field.value = "4096"
        field.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert rt.compact_reserve_tokens == 4096
        assert json.loads(cfg.read_text())["compact_reserve_tokens"] == 4096
        assert "Saved" in str(screen.query_one("#settings-status").render())


async def test_invalid_value_is_rejected_and_the_field_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path, monkeypatch)
    rt = _rt()
    screen = SettingsScreen(rt)  # type: ignore[arg-type]
    app = _Host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        field = screen.query_one("#reserve", Input)
        field.value = "10"
        field.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert rt.compact_reserve_tokens == 16_384
        assert field.value == "16384"
        assert "Invalid" in str(screen.query_one("#settings-status").render())


async def test_the_notifications_switch_saves_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _store(tmp_path, monkeypatch)
    rt = _rt()
    screen = SettingsScreen(rt)  # type: ignore[arg-type]
    app = _Host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        screen.query_one("#notifications", Switch).value = False
        await pilot.pause()
        assert rt.notifications is False
        assert json.loads(cfg.read_text())["notifications"] is False


async def test_choosing_a_theme_applies_and_persists_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _store(tmp_path, monkeypatch)
    screen = SettingsScreen(_rt())  # type: ignore[arg-type]
    app = _Host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        screen.query_one("#theme", Select).value = "nord"
        await pilot.pause()
        assert app.theme == "nord"
        assert json.loads(cfg.read_text())["theme"] == "nord"


async def test_escape_closes_the_screen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _store(tmp_path, monkeypatch)
    screen = SettingsScreen(_rt())  # type: ignore[arg-type]
    app = _Host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, SettingsScreen)


async def test_opening_the_screen_does_not_persist_the_theme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Building the Select fires Changed with the app's theme; that is not a choice."""
    cfg = _store(tmp_path, monkeypatch)
    screen = SettingsScreen(_rt())  # type: ignore[arg-type]
    app = _Host(screen)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
    assert not cfg.exists()


async def test_the_screen_fills_the_inline_region(tmp_path: Path) -> None:
    """A screen whose children are all `%`/`1fr` reports zero intrinsic height.

    In a normal App that is invisible (the screen gets the terminal anyway); in
    the inline dock Textual asks the screen how many rows it needs, so a missing
    `height: 100%` renders the screen into nothing.
    """
    from textual.geometry import Size

    screen = SettingsScreen(_rt())  # type: ignore[arg-type]
    app = _Host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert screen._get_inline_height(Size(100, 30)) == 30
