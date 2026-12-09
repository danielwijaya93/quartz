"""Flat inline MCP server screen: list, toggle, remove, and add."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any, ClassVar

from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Select, Static

from quartz.core.commands import CommandResult, cmd_mcp, format_mcp_detail
from quartz.core.commands.mcp_cmds import areload_runtime_mcp
from quartz.mcp.config import add_mcp_server, default_mcp_config_path, load_raw_mcp_config

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

_NAME_WIDTH = 22
_STATE_WIDTH = 6
_HINT = "Keyboard: ↑/↓ Navigate  ←/→/enter Toggle  a Add  d Remove  e/x All on/off  esc Close"


class McpAddScreen(ModalScreen[dict[str, Any] | None]):
    """Form for one server: name, transport, target, optional KEY=VALUE."""

    BINDINGS: ClassVar[list[Any]] = [Binding("escape", "cancel", "Cancel", priority=True)]

    DEFAULT_CSS = """
    McpAddScreen {
        align: left top;
        background: ansi_default;
        color: ansi_default;
    }
    McpAddScreen:inline {
        height: auto;
        border: none;
    }
    McpAddScreen #dialog {
        width: 100%;
        height: auto;
        border-top: solid $panel;
        background: ansi_default;
        color: ansi_default;
        padding: 1 2 0 2;
    }
    McpAddScreen #dialog-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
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
            yield Static("Add MCP server", id="dialog-title")
            yield Static("Name", classes="field-label")
            yield Input(placeholder="server name", id="name")
            yield Static("Transport", classes="field-label")
            yield Select(
                [("stdio (local command)", "stdio"), ("http (Streamable HTTP URL)", "http")],
                value="stdio",
                allow_blank=False,
                id="transport",
            )
            yield Static("Command & args (stdio) or URL (http)", classes="field-label")
            yield Input(placeholder="npx -y @modelcontextprotocol/server-filesystem .", id="target")
            yield Static("Optional header/env (KEY=VALUE)", classes="field-label")
            yield Input(placeholder="KEY=VALUE", id="kv")
            yield Static("", id="form-status")
            yield Button("Save", id="save", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#name", Input).focus()

    def _fail(self, message: str) -> None:
        self.query_one("#form-status", Static).update(f"[red]{escape(message)}[/red]")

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
    """Flat inline list of configured MCP servers with in-place actions."""

    BINDINGS: ClassVar[list[Any]] = [
        Binding("escape", "close", "Close", priority=True),
        Binding("ctrl+c", "close", show=False, priority=True),
        Binding("a", "add", "Add"),
        Binding("t", "toggle_server", "Toggle"),
        Binding("d", "remove", "Remove"),
        Binding("e", "enable_all", show=False),
        Binding("x", "disable_all", show=False),
    ]

    DEFAULT_CSS = """
    McpScreen {
        align: left top;
        background: ansi_default;
        color: ansi_default;
    }
    McpScreen:inline {
        height: auto;
        border: none;
    }
    McpScreen #dialog {
        width: 100%;
        height: auto;
        border-top: solid $panel;
        background: ansi_default;
        color: ansi_default;
        padding: 1 2 0 2;
    }
    McpScreen #dialog-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    McpScreen #servers {
        height: auto;
        margin-bottom: 1;
    }
    McpScreen #mcp-status {
        height: auto;
        display: none;
    }
    McpScreen #mcp-status.visible {
        display: block;
        margin-bottom: 1;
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
        self._names: list[str] = []
        self._cursor = 0

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static("MCP Servers", id="dialog-title")
            yield Static("", id="servers")
            yield Static("", id="mcp-status")
            yield Static(_HINT, id="mcp-hint")

    def on_mount(self) -> None:
        self._reload()

    # -- data & rendering ------------------------------------------------
    def _reload(self, *, clear_status: bool = True) -> None:
        self._servers = {
            name: spec
            for name, spec in sorted(load_raw_mcp_config(self._cfg).items())
            if isinstance(spec, dict)
        }
        self._names = list(self._servers.keys())
        if self._names:
            self._cursor = max(0, min(self._cursor, len(self._names) - 1))
        else:
            self._cursor = 0
        self._render_list()
        if clear_status:
            self._set_status("")

    def _render_list(self) -> None:
        widget = self.query_one("#servers", Static)
        if not self._names:
            widget.update(Text("  No MCP servers configured. Press a to add one.", style="dim"))
            return
        lines = Text()
        for idx, name in enumerate(self._names):
            if idx > 0:
                lines.append("\n")
            spec = self._servers[name]
            enabled = spec.get("enabled", True) is not False
            state = "on" if enabled else "off"
            detail = format_mcp_detail(spec)
            selected = idx == self._cursor
            prefix = "> " if selected else "  "
            name_col = f"{name:<{_NAME_WIDTH}}"
            state_col = f"{state:<{_STATE_WIDTH}}"
            if selected:
                lines.append(prefix, style="bold cyan")
                lines.append(name_col, style="bold cyan")
                lines.append(state_col, style="bold green" if enabled else "bold yellow")
                lines.append(detail, style="dim")
            else:
                lines.append(prefix)
                lines.append(name_col)
                lines.append(state_col, style="green" if enabled else "dim")
                lines.append(detail, style="dim")
        widget.update(lines)

    def _set_status(self, message: str) -> None:
        status = self.query_one("#mcp-status", Static)
        if not message:
            status.update("")
            status.remove_class("visible")
            return
        status.update(escape(message))
        status.add_class("visible")

    def _selected(self) -> str | None:
        if not self._names:
            return None
        self._cursor = max(0, min(self._cursor, len(self._names) - 1))
        return self._names[self._cursor]

    async def _apply(self, arg: str) -> None:
        raw = cmd_mcp(self._rt, arg)
        result = await raw if inspect.isawaitable(raw) else raw
        msg = result.message if isinstance(result, CommandResult) and result.message else ""
        self._reload(clear_status=not msg)
        if msg:
            self._set_status(msg)

    # -- navigation ------------------------------------------------------
    async def on_key(self, event: events.Key) -> None:
        if event.key == "up":
            if self._names:
                self._cursor = (self._cursor - 1) % len(self._names)
                self._render_list()
            event.stop()
            event.prevent_default()
        elif event.key == "down":
            if self._names:
                self._cursor = (self._cursor + 1) % len(self._names)
                self._render_list()
            event.stop()
            event.prevent_default()
        elif event.key in ("left", "right", "enter"):
            event.stop()
            event.prevent_default()
            await self.action_toggle_server()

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
