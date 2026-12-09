"""The MCP server screen: list, toggle, remove, and add without a menu loop.

`/mcp` used to re-open a picker after every action. The loop existed because the
picker cannot hold state; a screen can, so it stays open and reflects the config
after each change. Adding is a second, small form screen, pushed with a callback
rather than awaited, because screens push screens.
"""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any, ClassVar

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.coordinate import Coordinate
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, Select, Static

from quartz.core.commands import CommandResult, cmd_mcp, format_mcp_detail
from quartz.core.commands.mcp_cmds import areload_runtime_mcp
from quartz.mcp.config import add_mcp_server, default_mcp_config_path, load_raw_mcp_config

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

_HINT = " a add · t toggle · d remove · e enable all · x disable all · esc close"


class McpAddScreen(ModalScreen[dict[str, Any] | None]):
    """Form for one server: name, transport, target, optional KEY=VALUE."""

    BINDINGS: ClassVar[list[Any]] = [Binding("escape", "cancel", "Cancel", priority=True)]

    DEFAULT_CSS = """
    McpAddScreen {
        align: center middle;
        background: $background 60%;
    }
    McpAddScreen #dialog {
        width: 90%;
        max-width: 80;
        height: auto;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    McpAddScreen #dialog-title {
        text-style: bold;
        color: $accent;
    }
    McpAddScreen .field-label {
        color: $text-muted;
    }
    McpAddScreen Input, McpAddScreen Select {
        width: 60;
    }
    McpAddScreen #form-status {
        height: auto;
    }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(" Add MCP server", id="dialog-title")
            yield Static(" Name", classes="field-label")
            yield Input(placeholder="server name", id="name")
            yield Static(" Transport", classes="field-label")
            yield Select(
                [("stdio (local command)", "stdio"), ("http (Streamable HTTP URL)", "http")],
                value="stdio",
                allow_blank=False,
                id="transport",
            )
            yield Static(" Command & args (stdio) or URL (http)", classes="field-label")
            yield Input(placeholder="npx -y @modelcontextprotocol/server-filesystem .", id="target")
            yield Static(" Optional header/env (KEY=VALUE)", classes="field-label")
            yield Input(placeholder="KEY=VALUE", id="kv")
            yield Static("", id="form-status")
            yield Button("Save", id="save", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#name", Input).focus()

    def _fail(self, message: str) -> None:
        from rich.markup import escape

        self.query_one("#form-status", Static).update(f" [red]{escape(message)}[/red]")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save":
            self._save()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._save()

    def _save(self) -> None:
        name = self.query_one("#name", Input).value.strip()
        target = self.query_one("#target", Input).value.strip()
        transport = str(self.query_one("#transport", Select).value)
        if not name:
            self._fail("Name cannot be empty.")
            return
        if not target:
            self._fail("A command or URL is required.")
            return
        spec: dict[str, Any] = {}
        if transport == "http":
            spec["url"] = target
            kv_key = "headers"
        else:
            import shlex

            try:
                parts = shlex.split(target)
            except ValueError as exc:
                self._fail(f"Invalid command syntax: {exc}")
                return
            if not parts:
                self._fail("A command or URL is required.")
                return
            spec["command"] = parts[0]
            if len(parts) > 1:
                spec["args"] = parts[1:]
            kv_key = "env"
        kv_raw = self.query_one("#kv", Input).value.strip()
        if kv_raw and "=" in kv_raw:
            key, value = kv_raw.split("=", 1)
            if key.strip():
                spec[kv_key] = {key.strip(): value.strip()}
        self.dismiss({"name": name, "spec": spec})

    def action_cancel(self) -> None:
        self.dismiss(None)


class McpScreen(ModalScreen[None]):
    """Live list of configured MCP servers with in-place actions."""

    BINDINGS: ClassVar[list[Any]] = [
        Binding("escape", "close", "Close", priority=True),
        Binding("a", "add", "Add"),
        Binding("t", "toggle_server", "Toggle"),
        Binding("d", "remove", "Remove"),
        Binding("e", "enable_all", show=False),
        Binding("x", "disable_all", show=False),
    ]

    DEFAULT_CSS = """
    McpScreen {
        align: center middle;
        background: $background 60%;
    }
    McpScreen #dialog {
        width: 95%;
        max-width: 110;
        height: auto;
        max-height: 90%;
        border: round $accent;
        background: $surface;
        padding: 0 1;
    }
    McpScreen #dialog-title {
        text-style: bold;
        color: $accent;
    }
    McpScreen #servers {
        height: 10;
    }
    McpScreen #mcp-status {
        height: auto;
    }
    McpScreen #mcp-hint {
        color: $text-muted;
    }
    """

    def __init__(self, rt: AgentRuntime) -> None:
        super().__init__()
        self._rt = rt
        self._cfg = default_mcp_config_path()
        self._servers: dict[str, Any] = {}

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(" MCP servers", id="dialog-title")
            yield DataTable(id="servers", cursor_type="row", zebra_stripes=True)
            yield Static("", id="mcp-status")
            yield Static(_HINT, id="mcp-hint")

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_column("name", key="name", width=20)
        table.add_column("enabled", key="enabled", width=8)
        table.add_column("detail", key="detail")
        table.focus()
        self._reload()

    # -- data ------------------------------------------------------------
    def _reload(self, *, clear_status: bool = True) -> None:
        self._servers = load_raw_mcp_config(self._cfg)
        table = self.query_one(DataTable)
        table.clear()
        for name, spec in sorted(self._servers.items()):
            if not isinstance(spec, dict):
                continue
            enabled = spec.get("enabled", True) is not False
            table.add_row(name, "yes" if enabled else "no", format_mcp_detail(spec), key=name)
        if table.row_count:
            table.move_cursor(row=0)
        if clear_status:
            self._set_status("")

    def _set_status(self, message: str) -> None:
        self.query_one("#mcp-status", Static).update(f" {message}" if message else "")

    def _selected(self) -> str | None:
        table = self.query_one(DataTable)
        if not table.row_count:
            return None
        row = table.cursor_row
        if row < 0:
            return None
        return str(table.coordinate_to_cell_key(Coordinate(row, 0)).row_key.value)

    async def _apply(self, arg: str) -> None:
        raw = cmd_mcp(self._rt, arg)
        result = await raw if inspect.isawaitable(raw) else raw
        msg = result.message if isinstance(result, CommandResult) and result.message else ""
        self._reload(clear_status=not msg)
        if msg:
            self._set_status(msg)

    # -- actions ---------------------------------------------------------
    async def action_toggle_server(self) -> None:
        name = self._selected()
        if name is None:
            return
        spec = self._servers.get(name) or {}
        enabled = spec.get("enabled", True) is not False
        await self._apply(f"{'disable' if enabled else 'enable'} {name}")

    async def action_remove(self) -> None:
        name = self._selected()
        if name is not None:
            await self._apply(f"remove {name}")

    async def action_enable_all(self) -> None:
        await self._apply("enable --all")

    async def action_disable_all(self) -> None:
        await self._apply("disable --all")

    def action_add(self) -> None:
        self.app.push_screen(McpAddScreen(), callback=self._added)

    def _added(self, result: dict[str, Any] | None) -> None:
        if not result:
            return
        add_mcp_server(result["name"], result["spec"], self._cfg)
        self._reload()
        self._set_status(f"Saved {result['name']}.")
        self.run_worker(areload_runtime_mcp(self._rt), group="mcp", exit_on_error=False)

    def action_close(self) -> None:
        self.dismiss(None)
