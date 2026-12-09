"""Flat, searchable settings screen matching the inline terminal aesthetic."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from quartz.core.commands import CommandResult
from quartz.core.commands.settings_cmds import cmd_settings
from quartz.core.prompt import list_global_agents_profiles
from quartz.settings import DEFAULT_THEME, load_settings
from quartz.tui.palette import palette_for, set_active_palette, theme_names, uses_terminal_palette

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

SettingKind = Literal["theme", "agents", "bool", "int", "action"]


@dataclasses.dataclass(frozen=True)
class _SettingItem:
    key: str
    label: str
    description: str
    kind: SettingKind
    presets: tuple[int, ...] = ()


_ITEMS: tuple[_SettingItem, ...] = (
    _SettingItem(
        key="theme",
        label="Theme",
        description="Color theme for the dock and transcript. Terminal-palette themes inherit your terminal colors.",
        kind="theme",
    ),
    _SettingItem(
        key="agents",
        label="Agents Profile",
        description="Global ~/.quartz/AGENTS.md profile (default, AGENTS.<name>.md, or off). Applies immediately.",
        kind="agents",
    ),
    _SettingItem(
        key="notifications",
        label="Notifications",
        description="Send desktop/terminal notifications when a turn or background job finishes.",
        kind="bool",
    ),
    _SettingItem(
        key="reserve",
        label="Reserve Tokens",
        description="Tokens held back from the context window before auto-compaction triggers.",
        kind="int",
        presets=(1024, 2048, 4096, 8192, 16384, 32768, 65536),
    ),
    _SettingItem(
        key="keep",
        label="Keep Recent Tokens",
        description="Approximate token budget of recent turns preserved verbatim during compaction.",
        kind="int",
        presets=(4096, 8192, 16000, 32000, 64000, 128000),
    ),
    _SettingItem(
        key="progress",
        label="Progress Every N Calls",
        description="Emit a brief progress update every N ipython calls (0 disables updates).",
        kind="int",
        presets=(0, 1, 2, 3, 5, 10, 20),
    ),
    _SettingItem(
        key="reset",
        label="Reset Defaults",
        description="Restore all settings to their default values.",
        kind="action",
    ),
)

_LABEL_WIDTH = 28
_HINT_BROWSE = "Keyboard: ↑/↓ Navigate  ←/→ Change  enter Select  esc Clear Search/Exit"
_HINT_EDIT = "Keyboard: enter Save  esc Cancel"


def _step_preset(current: int, presets: tuple[int, ...], delta: int) -> int:
    """Step to the next/previous preset value from ``current``."""
    if not presets:
        return current
    if current in presets:
        idx = (presets.index(current) + delta) % len(presets)
        return presets[idx]
    if delta > 0:
        for val in presets:
            if val > current:
                return val
        return presets[0]
    for val in reversed(presets):
        if val < current:
            return val
    return presets[-1]


class SettingsScreen(ModalScreen[None]):
    """Flat, searchable settings list; edits go through `cmd_settings` immediately."""

    BINDINGS: ClassVar[list[Any]] = [
        Binding("escape", "handle_escape", "Close", priority=True),
        Binding("ctrl+c", "close", show=False, priority=True),
    ]

    DEFAULT_CSS = """
    SettingsScreen {
        align: left top;
        background: ansi_default;
        color: ansi_default;
    }
    SettingsScreen:inline {
        height: auto;
        border: none;
    }
    SettingsScreen #dialog {
        width: 100%;
        height: auto;
        border-top: solid $panel;
        background: ansi_default;
        color: ansi_default;
        padding: 1 2 0 2;
    }
    SettingsScreen #dialog-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    SettingsScreen #search-row {
        height: 1;
        margin-bottom: 1;
    }
    SettingsScreen #search-label {
        width: auto;
        color: $text-muted;
    }
    SettingsScreen #settings-search {
        width: 36;
        height: 1;
        border: none;
        padding: 0;
        background: ansi_default;
        color: ansi_default;
    }
    SettingsScreen #settings-list {
        height: auto;
        margin-bottom: 1;
    }
    SettingsScreen #settings-desc {
        height: auto;
        color: $text-muted;
        margin-bottom: 1;
    }
    SettingsScreen #edit-row {
        height: 1;
        margin-bottom: 1;
        display: none;
    }
    SettingsScreen #edit-row.visible {
        display: block;
    }
    SettingsScreen #edit-label {
        width: auto;
        color: $accent;
    }
    SettingsScreen #edit-input {
        width: 24;
        height: 1;
        border: none;
        padding: 0;
        background: ansi_default;
        color: ansi_default;
    }
    SettingsScreen #settings-status {
        height: auto;
        display: none;
    }
    SettingsScreen #settings-status.visible {
        display: block;
        margin-bottom: 1;
    }
    SettingsScreen #settings-count {
        height: 1;
        color: $text-muted;
        margin-bottom: 1;
    }
    SettingsScreen #settings-hint {
        height: 1;
        color: $text-muted;
    }
    """

    def __init__(self, rt: AgentRuntime) -> None:
        super().__init__()
        self._rt = rt
        self._filtered: list[_SettingItem] = list(_ITEMS)
        self._cursor = 0
        self._editing_key: str | None = None

    # -- composition -----------------------------------------------------
    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static("Settings", id="dialog-title")
            with Horizontal(id="search-row"):
                yield Static("Search: ", id="search-label")
                yield Input(placeholder="", id="settings-search")
            yield Static("", id="settings-list")
            yield Static("", id="settings-desc")
            with Horizontal(id="edit-row"):
                yield Static("", id="edit-label")
                yield Input(placeholder="", id="edit-input", type="integer")
            yield Static("", id="settings-status")
            yield Static("", id="settings-count")
            yield Static(_HINT_BROWSE, id="settings-hint")

    def on_mount(self) -> None:
        self._render_all()
        self.query_one("#settings-search", Input).focus()

    # -- value helpers ---------------------------------------------------
    def _int_value(self, key: str) -> int:
        attr = {
            "reserve": "compact_reserve_tokens",
            "keep": "keep_recent_tokens",
            "progress": "progress_every",
        }[key]
        return int(getattr(self._rt, attr, 0))

    def _display_value(self, item: _SettingItem) -> str:
        if item.kind == "theme":
            name = self.app.theme
            return f"{name} (terminal)" if uses_terminal_palette(name) else name
        if item.kind == "agents":
            return load_settings().agents_profile
        if item.kind == "bool":
            return "on" if bool(getattr(self._rt, "notifications", True)) else "off"
        if item.kind == "int":
            val = self._int_value(item.key)
            if item.key == "progress" and val == 0:
                return "off (0)"
            return f"{val:,}"
        return "enter to reset"

    def _current_item(self) -> _SettingItem | None:
        if not self._filtered:
            return None
        self._cursor = max(0, min(self._cursor, len(self._filtered) - 1))
        return self._filtered[self._cursor]

    # -- rendering -------------------------------------------------------
    def _render_all(self) -> None:
        list_widget = self.query_one("#settings-list", Static)
        desc_widget = self.query_one("#settings-desc", Static)
        count_widget = self.query_one("#settings-count", Static)

        if not self._filtered:
            list_widget.update(Text("  No matching settings.", style="dim"))
            desc_widget.update("")
            count_widget.update(f"[0 of {len(_ITEMS)} items]")
            return

        self._cursor = max(0, min(self._cursor, len(self._filtered) - 1))
        lines = Text()
        for idx, item in enumerate(self._filtered):
            if idx > 0:
                lines.append("\n")
            selected = idx == self._cursor
            prefix = "> " if selected else "  "
            label_padded = f"{item.label:<{_LABEL_WIDTH}}"
            val = self._display_value(item)
            if selected:
                lines.append(prefix, style="bold cyan")
                lines.append(label_padded, style="bold cyan")
                lines.append(val, style="bold")
            else:
                lines.append(prefix)
                lines.append(label_padded)
                lines.append(val, style="dim")

        list_widget.update(lines)
        current = self._filtered[self._cursor]
        desc_widget.update(current.description)
        count_widget.update(f"[1-{len(self._filtered)} of {len(_ITEMS)} items]")

    def _set_status(self, message: str, *, error: bool = False) -> None:
        status = self.query_one("#settings-status", Static)
        if not message:
            status.update("")
            status.remove_class("visible")
            return
        safe = escape(message)
        status.update(f"[red]{safe}[/red]" if error else f"[green]{safe}[/green]")
        status.add_class("visible")

    # -- mutations -------------------------------------------------------
    def _apply_theme_to_app(self, name: str) -> None:
        apply_fn = getattr(self.app, "apply_theme", None)
        if callable(apply_fn):
            apply_fn(name)
        else:
            self.app.theme = name
            set_active_palette(palette_for(self.app.current_theme))

    def _apply(self, arg: str) -> bool:
        result = cmd_settings(self._rt, arg)
        if not isinstance(result, CommandResult):
            self._set_status("Nothing was saved.", error=True)
            return False
        if result.kind == "error":
            self._set_status(result.message, error=True)
            return False
        self._set_status(result.body)
        return True

    def _change_current(self, delta: int) -> None:
        item = self._current_item()
        if item is None:
            return
        if item.kind == "theme":
            names = theme_names()
            cur = self.app.theme
            idx = names.index(cur) if cur in names else 0
            nxt = names[(idx + delta) % len(names)]
            self._apply_theme_to_app(nxt)
            self._apply(f"theme {nxt}")
        elif item.kind == "agents":
            profiles = list_global_agents_profiles()
            cur = load_settings().agents_profile
            idx = profiles.index(cur) if cur in profiles else 0
            nxt = profiles[(idx + delta) % len(profiles)]
            self._apply(f"agents {nxt}")
        elif item.kind == "bool":
            new_val = not bool(getattr(self._rt, "notifications", True))
            self._apply(f"notifications {'on' if new_val else 'off'}")
        elif item.kind == "int":
            nxt_val = _step_preset(self._int_value(item.key), item.presets, delta)
            self._apply(f"{item.key} {nxt_val}")
        self._render_all()

    def _begin_int_edit(self, item: _SettingItem) -> None:
        self._editing_key = item.key
        edit_row = self.query_one("#edit-row", Horizontal)
        self.query_one("#edit-label", Static).update(f"Edit {item.label}: ")
        edit_input = self.query_one("#edit-input", Input)
        edit_input.value = str(self._int_value(item.key))
        edit_row.add_class("visible")
        self.query_one("#settings-hint", Static).update(_HINT_EDIT)
        edit_input.focus()
        edit_input.cursor_position = len(edit_input.value)

    def _end_int_edit(self) -> None:
        self._editing_key = None
        self.query_one("#edit-row", Horizontal).remove_class("visible")
        self.query_one("#settings-hint", Static).update(_HINT_BROWSE)
        self.query_one("#settings-search", Input).focus()

    def _activate_current(self) -> None:
        item = self._current_item()
        if item is None:
            return
        if item.kind in ("theme", "agents", "bool"):
            self._change_current(1)
        elif item.kind == "int":
            self._begin_int_edit(item)
        elif item.kind == "action" and item.key == "reset" and self._apply("reset"):
            self._apply_theme_to_app(DEFAULT_THEME)
            self._render_all()

    # -- events ----------------------------------------------------------
    def _refilter(self, query: str) -> None:
        needle = query.strip().lower()
        if needle:
            self._filtered = [
                item
                for item in _ITEMS
                if needle in item.label.lower()
                or needle in item.key.lower()
                or needle in item.description.lower()
            ]
        else:
            self._filtered = list(_ITEMS)
        self._cursor = 0
        self._render_all()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "settings-search":
            self._refilter(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        if event.input.id == "settings-search":
            self._activate_current()
        elif event.input.id == "edit-input" and self._editing_key is not None:
            raw = event.input.value.strip()
            self._apply(f"{self._editing_key} {raw}")
            self._end_int_edit()
            self._render_all()

    def on_key(self, event: events.Key) -> None:
        if self._editing_key is not None:
            return
        if event.key == "up":
            if self._filtered:
                self._cursor = (self._cursor - 1) % len(self._filtered)
                self._render_all()
            event.stop()
            event.prevent_default()
        elif event.key == "down":
            if self._filtered:
                self._cursor = (self._cursor + 1) % len(self._filtered)
                self._render_all()
            event.stop()
            event.prevent_default()
        elif event.key == "left":
            self._change_current(-1)
            event.stop()
            event.prevent_default()
        elif event.key == "right":
            self._change_current(1)
            event.stop()
            event.prevent_default()

    # -- actions ---------------------------------------------------------
    def action_handle_escape(self) -> None:
        if self._editing_key is not None:
            self._end_int_edit()
            return
        search = self.query_one("#settings-search", Input)
        if search.value:
            search.value = ""
            self._refilter("")
            return
        self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)
