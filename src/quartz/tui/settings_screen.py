"""Settings as one dialog: every value visible, edits applied and echoed in place.

Same shape as the pickers that already work in the dock: a `ModalScreen` that
centers a dialog whose height comes from its content. Nothing declares a screen
height -- Textual's `Screen:inline` rule owns that, and fighting it is what made
this render into zero rows.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Select, Static, Switch, TabbedContent, TabPane

from quartz.core.commands import CommandResult
from quartz.core.commands.settings_cmds import cmd_settings
from quartz.tui.palette import theme_names, uses_terminal_palette

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

_FIELDS = (
    ("reserve", "Reserve tokens", "held back from the context window"),
    ("keep", "Keep recent tokens", "recent turns never compacted away"),
    ("progress", "Progress every N calls", "0 disables progress updates"),
)


class SettingsScreen(ModalScreen[None]):
    """Tabbed settings editor; each change goes through `cmd_settings` immediately."""

    BINDINGS: ClassVar[list[Any]] = [
        Binding("escape", "close", "Close", priority=True),
        Binding("down", "focus_next", show=False),
        Binding("up", "focus_previous", show=False),
    ]

    DEFAULT_CSS = """
    SettingsScreen {
        align: center middle;
        background: $background 60%;
    }
    SettingsScreen #dialog {
        width: 90%;
        max-width: 90;
        height: auto;
        max-height: 90%;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    SettingsScreen #dialog-title {
        text-style: bold;
        color: $accent;
    }
    SettingsScreen TabbedContent {
        height: auto;
    }
    SettingsScreen TabPane {
        height: auto;
        padding: 0 1;
    }
    SettingsScreen .field-label {
        color: $text-muted;
    }
    SettingsScreen Input {
        width: 40;
    }
    SettingsScreen #settings-status {
        height: auto;
    }
    SettingsScreen #settings-hint {
        color: $text-muted;
    }
    """

    def __init__(self, rt: AgentRuntime) -> None:
        super().__init__()
        self._rt = rt
        self._loading = False
        self._theme_at_open = ""

    # -- composition -----------------------------------------------------
    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(" Settings", id="dialog-title")
            with TabbedContent(id="settings-tabs"):
                with TabPane("Context", id="context"):
                    for field, label, hint in _FIELDS:
                        yield Static(f" {label} — {hint}", classes="field-label")
                        yield Input(value=self._value(field), id=field, type="integer")
                    yield Button("Reset all to defaults", id="reset", variant="warning")
                with TabPane("Notifications", id="notifications-pane"):
                    yield Static(" Desktop notifications", classes="field-label")
                    yield Switch(value=bool(getattr(self._rt, "notifications", True)), id="notifications")
                with TabPane("Appearance", id="appearance"):
                    yield Static(" Theme", classes="field-label")
                    yield Select(
                        [
                            (f"{name}  · terminal palette" if uses_terminal_palette(name) else name, name)
                            for name in theme_names()
                        ],
                        value=self.app.theme,
                        allow_blank=False,
                        id="theme",
                    )
            yield Static("", id="settings-status")
            yield Static(" ↑/↓ fields · tab moves focus · enter saves · esc closes", id="settings-hint")

    def on_mount(self) -> None:
        # Constructing Select fires Changed for the value it was built with; that is
        # not a user choice, and saving it would overwrite the real preference.
        self._theme_at_open = self.app.theme
        self.query_one("#reserve", Input).focus()

    # -- state -----------------------------------------------------------
    def _value(self, field: str) -> str:
        attr = {
            "reserve": "compact_reserve_tokens",
            "keep": "keep_recent_tokens",
            "progress": "progress_every",
        }[field]
        return str(getattr(self._rt, attr, 0))

    def _reload(self) -> None:
        """Rewrite widgets from the runtime after a reset or a rejected edit."""
        self._loading = True
        try:
            for field, _label, _hint in _FIELDS:
                self.query_one(f"#{field}", Input).value = self._value(field)
            self.query_one("#notifications", Switch).value = bool(
                getattr(self._rt, "notifications", True)
            )
            self.query_one("#theme", Select).value = self.app.theme
        finally:
            self._loading = False

    def _status(self, message: str, *, error: bool = False) -> None:
        status = self.query_one("#settings-status", Static)
        status.update(f" [red]{message}[/red]" if error else f" [green]{message}[/green]")

    def _apply(self, arg: str) -> bool:
        result = cmd_settings(self._rt, arg)
        if not isinstance(result, CommandResult):
            self._status("Nothing was saved.", error=True)
            return False
        if result.kind == "error":
            self._status(result.message, error=True)
            self._reload()
            return False
        self._status(result.body)
        return True

    # -- events ----------------------------------------------------------
    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        field = event.input.id or ""
        if field in {name for name, _label, _hint in _FIELDS}:
            self._apply(f"{field} {event.input.value.strip()}")

    def on_switch_changed(self, event: Switch.Changed) -> None:
        if self._loading or event.switch.id != "notifications":
            return
        self._apply(f"notifications {'on' if event.value else 'off'}")

    def on_select_changed(self, event: Select.Changed) -> None:
        if self._loading or event.select.id != "theme" or event.value is Select.NULL:
            return
        name = str(event.value)
        if name == self._theme_at_open:
            return
        self._theme_at_open = name
        apply_fn = getattr(self.app, "apply_theme", None)
        if callable(apply_fn):
            apply_fn(name)
        else:
            self.app.theme = name
            from quartz.tui.palette import palette_for, set_active_palette

            set_active_palette(palette_for(self.app.current_theme))
        self._apply(f"theme {name}")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "reset" and self._apply("reset"):
            self._reload()

    def action_close(self) -> None:
        self.dismiss(None)
