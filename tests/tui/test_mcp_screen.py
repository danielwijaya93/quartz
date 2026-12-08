"""The MCP screen: list, toggle, remove, add — in place, no menu loop."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from textual.app import App
from textual.widgets import Button, DataTable, Input

from quartz.mcp.client import load_raw_mcp_config
from quartz.tui.mcp_screen import McpAddScreen, McpScreen


class _Host(App[None]):
    def __init__(self, screen: McpScreen) -> None:
        super().__init__()
        self._screen = screen

    def on_mount(self) -> None:
        self.push_screen(self._screen)


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, servers: dict) -> Path:
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    monkeypatch.setenv("MCP_CONFIG", str(cfg))
    return cfg


def _rt() -> SimpleNamespace:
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
    screen = McpScreen(_rt())  # type: ignore[arg-type]
    app = _Host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        table = screen.query_one(DataTable)
        assert table.row_count == 2
        assert str(table.get_cell_at((0, 0))) == "alpha"
        assert str(table.get_cell_at((0, 1))) == "yes"
        assert str(table.get_cell_at((1, 1))) == "no"


async def test_toggle_disables_the_highlighted_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch, {"alpha": {"command": "npx"}})
    screen = McpScreen(_rt())  # type: ignore[arg-type]
    app = _Host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press("t")
        await pilot.pause()
        assert load_raw_mcp_config(cfg)["alpha"]["enabled"] is False
        assert str(screen.query_one(DataTable).get_cell_at((0, 1))) == "no"


async def test_remove_deletes_the_highlighted_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch, {"alpha": {"command": "npx"}})
    screen = McpScreen(_rt())  # type: ignore[arg-type]
    app = _Host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()
        assert "alpha" not in load_raw_mcp_config(cfg)
        assert screen.query_one(DataTable).row_count == 0


async def test_add_pushes_a_form_and_saves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _config(tmp_path, monkeypatch, {})
    screen = McpScreen(_rt())  # type: ignore[arg-type]
    app = _Host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        assert isinstance(app.screen, McpAddScreen)
        form = app.screen
        form.query_one("#name", Input).value = "srv2"
        form.query_one("#target", Input).value = "npx -y thing"
        form.query_one("#save", Button).press()
        await pilot.pause()
        saved = load_raw_mcp_config(cfg)
        assert saved["srv2"]["command"] == "npx"
        assert saved["srv2"]["args"] == ["-y", "thing"]
        assert screen.query_one(DataTable).row_count == 1


async def test_the_form_requires_a_name_and_a_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, {})
    screen = McpScreen(_rt())  # type: ignore[arg-type]
    app = _Host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        form = app.screen
        form.query_one("#save", Button).press()
        await pilot.pause()
        assert isinstance(app.screen, McpAddScreen)
        assert "Name cannot be empty" in str(form.query_one("#form-status").render())
