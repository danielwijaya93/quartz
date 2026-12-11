"""Flat inline MCP server screen: list, toggle, remove, and add."""

from __future__ import annotations

import inspect
import shlex
from typing import TYPE_CHECKING, Any, ClassVar

from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from quartz.core.commands import CommandResult, cmd_mcp
from quartz.core.commands.mcp_cmds import areload_runtime_mcp, list_mcp_servers, save_mcp_server

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

_NAME_MIN_WIDTH = 22
_ADD_LABEL_WIDTH = 12
_HINT = "Keyboard: ↑/↓ Navigate  ←/→/enter Toggle  a Add  d Remove  e/x All on/off  esc Close"
_ADD_HINT = "Keyboard: ↑/↓/tab Field  ←/→ Transport  enter Save  esc Cancel"

_TRANSPORTS: tuple[str, ...] = ("stdio", "http")
_ROW_KEYS: tuple[str, ...] = ("name", "transport", "target", "kv")


class McpAddScreen(ModalScreen[dict[str, Any] | None]):
    """Flat borderless inline form for one server: name, transport, target, optional KEY=VALUE."""

    BINDINGS: ClassVar[list[Any]] = [
        Binding("escape", "cancel", "Cancel", priority=True),
        Binding("ctrl+c", "cancel", show=False, priority=True),
    ]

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
    McpAddScreen .form-row {
        height: 1;
    }
    McpAddScreen .form-label {
        width: auto;
    }
    McpAddScreen .form-input {
        width: 1fr;
        height: 1;
        border: none;
        padding: 0;
        background: ansi_default;
        color: ansi_default;
        &:focus {
            border: none;
        }
    }
    McpAddScreen #transport-value {
        width: auto;
        height: 1;
    }
    McpAddScreen #form-status {
        height: auto;
        display: none;
        margin-top: 1;
    }
    McpAddScreen #form-status.visible {
        display: block;
    }
    McpAddScreen #form-hint {
        color: $text-muted;
        margin-top: 1;
    }
    """

    def __init__(self) -> None:
        super().__init__()
        self._active = 0
        self._transport_idx = 0

    @property
    def _transport(self) -> str:
        return _TRANSPORTS[self._transport_idx]

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static("Add MCP server", id="dialog-title")
            with Horizontal(classes="form-row"):
                yield Static("", id="label-name", classes="form-label")
                yield Input(placeholder="server name", id="name", classes="form-input")
            with Horizontal(classes="form-row"):
                yield Static("", id="label-transport", classes="form-label")
                transport_val = Static("", id="transport-value")
                transport_val.can_focus = True
                yield transport_val
            with Horizontal(classes="form-row"):
                yield Static("", id="label-target", classes="form-label")
                yield Input(
                    placeholder="npx -y @modelcontextprotocol/server-filesystem .",
                    id="target",
                    classes="form-input",
                )
            with Horizontal(classes="form-row"):
                yield Static("", id="label-kv", classes="form-label")
                yield Input(placeholder="KEY=VALUE (optional)", id="kv", classes="form-input")
            yield Static("", id="form-status")
            yield Static(_ADD_HINT, id="form-hint")

    def on_mount(self) -> None:
        self._render_rows()
        self._focus_row(0)

    def _row_labels(self) -> dict[str, str]:
        is_http = self._transport == "http"
        return {
            "name": "Name",
            "transport": "Transport",
            "target": "URL" if is_http else "Command",
            "kv": "Header" if is_http else "Env",
        }

    def _render_rows(self) -> None:
        labels = self._row_labels()
        for idx, key in enumerate(_ROW_KEYS):
            active = idx == self._active
            prefix = "> " if active else "  "
            padded = f"{labels[key]:<{_ADD_LABEL_WIDTH}}"
            text = Text()
            if active:
                text.append(prefix, style="bold cyan")
                text.append(padded, style="bold cyan")
            else:
                text.append(prefix)
                text.append(padded, style="dim")
            self.query_one(f"#label-{key}", Static).update(text)

        t_text = Text()
        for idx, mode in enumerate(_TRANSPORTS):
            if idx > 0:
                t_text.append("  ")
            if idx == self._transport_idx:
                t_text.append(f"[{mode}]", style="bold cyan")
            else:
                t_text.append(mode, style="dim")
        self.query_one("#transport-value", Static).update(t_text)

        is_http = self._transport == "http"
        self.query_one("#target", Input).placeholder = (
            "https://example.com/mcp" if is_http else "npx -y @modelcontextprotocol/server-filesystem ."
        )
        self.query_one("#kv", Input).placeholder = (
            "Authorization=Bearer ... (optional)" if is_http else "KEY=VALUE (optional)"
        )

    def _focus_row(self, index: int) -> None:
        self._active = index % len(_ROW_KEYS)
        self._render_rows()
        key = _ROW_KEYS[self._active]
        if key == "transport":
            self.query_one("#transport-value", Static).focus()
        else:
            inp = self.query_one(f"#{key}", Input)
            inp.focus()
            inp.cursor_position = len(inp.value)

    def _toggle_transport(self, delta: int) -> None:
        self._transport_idx = (self._transport_idx + delta) % len(_TRANSPORTS)
        self._render_rows()

    def _fail(self, message: str) -> None:
        status = self.query_one("#form-status", Static)
        status.update(f"[red]{escape(message)}[/red]")
        status.add_class("visible")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        if (
            event.input.id == "name"
            and event.input.value.strip()
            and not self.query_one("#target", Input).value.strip()
        ):
            self._focus_row(_ROW_KEYS.index("target"))
            return
        self._save()

    def on_key(self, event: events.Key) -> None:
        if event.key in ("down", "tab"):
            self._focus_row(self._active + 1)
            event.stop()
            event.prevent_default()
        elif event.key in ("up", "shift+tab"):
            self._focus_row(self._active - 1)
            event.stop()
            event.prevent_default()
        elif _ROW_KEYS[self._active] == "transport":
            if event.key == "left":
                self._toggle_transport(-1)
                event.stop()
                event.prevent_default()
            elif event.key in ("right", "space"):
                self._toggle_transport(1)
                event.stop()
                event.prevent_default()
            elif event.key == "enter":
                self._focus_row(_ROW_KEYS.index("target"))
                event.stop()
                event.prevent_default()

    def _save(self) -> None:
        name = self.query_one("#name", Input).value.strip()
        target = self.query_one("#target", Input).value.strip()
        transport = self._transport
        if not name:
            self._fail("Name cannot be empty.")
            self._focus_row(0)
            return
        if not target:
            self._fail("A command or URL is required.")
            self._focus_row(_ROW_KEYS.index("target"))
            return
        spec: dict[str, Any] = {}
        if transport == "http":
            spec["url"] = target
            kv_key = "headers"
        else:
            try:
                parts = shlex.split(target)
            except ValueError as exc:
                self._fail(f"Invalid command syntax: {exc}")
                self._focus_row(_ROW_KEYS.index("target"))
                return
            if not parts:
                self._fail("A command or URL is required.")
                self._focus_row(_ROW_KEYS.index("target"))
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
        self._servers = list_mcp_servers()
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
        name_width = max(_NAME_MIN_WIDTH, max(len(n) for n in self._names) + 3)
        lines = Text()
        for idx, name in enumerate(self._names):
            if idx > 0:
                lines.append("\n")
            spec = self._servers[name]
            enabled = spec.get("enabled", True) is not False
            status = "enabled" if enabled else "disabled"
            selected = idx == self._cursor
            prefix = "> " if selected else "  "
            name_col = f"{name:<{name_width}}"
            if selected:
                lines.append(prefix, style="bold cyan")
                lines.append(name_col, style="bold cyan")
                lines.append(status, style="bold green" if enabled else "bold yellow")
            else:
                lines.append(prefix)
                lines.append(name_col)
                lines.append(status, style="green" if enabled else "dim")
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
        save_mcp_server(result["name"], result["spec"])
        self._reload()
        self._set_status(f"Saved {result['name']}.")
        self.run_worker(areload_runtime_mcp(self._rt), group="mcp", exit_on_error=False)

    def action_close(self) -> None:
        self.dismiss(None)
