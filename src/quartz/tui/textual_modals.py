"""Borderless inline modal screens and standalone runner for slash commands."""

from __future__ import annotations

from typing import Any, ClassVar

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from quartz.tui.palette import palette_for, register_themes, set_active_palette, theme_names, uses_terminal_palette
from quartz.tui.textual_support import StdoutInlineMixin, mouse_enabled, theme_name


class _ModalBase(ModalScreen[Any]):
    """Common Esc/Ctrl+C cancel behavior and borderless inline dialog frame."""

    BINDINGS: ClassVar[list[Any]] = [
        Binding("escape", "cancel", show=False, priority=True),
        Binding("ctrl+c", "cancel", show=False, priority=True),
    ]

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _dialog(self, *children: Any) -> Vertical:
        return Vertical(*children, id="dialog")


class OptionPicker(_ModalBase):
    """Arrow-key picker with a highlighted list and the current value preselected."""

    DEFAULT_CSS = """
    OptionPicker {
        align: left top;
        background: ansi_default;
        color: ansi_default;
    }
    OptionPicker:inline {
        height: auto;
        border: none;
    }
    OptionPicker #dialog {
        width: 100%;
        height: auto;
        border-top: solid $panel;
        background: ansi_default;
        color: ansi_default;
        padding: 1 2 0 2;
    }
    OptionPicker #dialog-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    OptionPicker #dialog-hint {
        color: $text-muted;
        margin-top: 1;
    }
    OptionPicker OptionList {
        height: auto;
        max-height: 14;
        border: none;
        background: ansi_default;
        color: ansi_default;
    }
    """

    def __init__(
        self,
        title: str,
        options: list[tuple[str, str]],
        current: str | None = None,
    ) -> None:
        super().__init__()
        self._title = title
        self._options = options
        self._current = current

    def compose(self) -> ComposeResult:
        yield self._dialog(
            Static(self._title, id="dialog-title"),
            OptionList(
                *[Option(label, id=value) for value, label in self._options],
                id="dialog-options",
            ),
            Static("Keyboard: ↑/↓ Navigate  enter Select  esc Cancel", id="dialog-hint"),
        )

    def on_mount(self) -> None:
        option_list = self.query_one("#dialog-options", OptionList)
        index = 0
        if self._current:
            for i, (value, _label) in enumerate(self._options):
                if value == self._current:
                    index = i
                    break
        if self._options:
            option_list.highlighted = index
        option_list.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option.id)


class SearchablePicker(_ModalBase):
    """Filter-as-you-type picker; unmatched text can still be submitted when allowed."""

    DEFAULT_CSS = """
    SearchablePicker {
        align: left top;
        background: ansi_default;
        color: ansi_default;
    }
    SearchablePicker:inline {
        height: auto;
        border: none;
    }
    SearchablePicker #dialog {
        width: 100%;
        height: auto;
        border-top: solid $panel;
        background: ansi_default;
        color: ansi_default;
        padding: 1 2 0 2;
    }
    SearchablePicker #dialog-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    SearchablePicker #search-row {
        height: 1;
        margin-bottom: 1;
    }
    SearchablePicker #search-label {
        width: auto;
        color: $text-muted;
    }
    SearchablePicker #dialog-filter {
        width: 40;
        height: 1;
        border: none;
        padding: 0;
        background: ansi_default;
        color: ansi_default;
    }
    SearchablePicker #dialog-hint {
        color: $text-muted;
        margin-top: 1;
    }
    SearchablePicker #dialog-detail {
        color: $text-muted;
        height: auto;
        max-height: 2;
    }
    SearchablePicker OptionList {
        height: auto;
        max-height: 14;
        border: none;
        background: ansi_default;
        color: ansi_default;
        & > .option-list--option-highlighted {
            color: $block-cursor-blurred-foreground;
            background: $block-cursor-blurred-background;
            text-style: bold;
        }
    }
    """

    _NAV_HINT = "Keyboard: ↑/↓ Navigate  home/end PgUp/PgDn Jump  enter Select  esc Cancel"

    def __init__(
        self,
        title: str,
        options: list[tuple[str, str]],
        current: str | None = None,
        *,
        allow_custom: bool = True,
        max_visible: int = 15,
        search_texts: dict[str, str] | None = None,
        details: dict[str, str] | None = None,
    ) -> None:
        super().__init__()
        self._title = title
        self._options = options
        self._current = current
        self._allow_custom = allow_custom
        self._max_visible = max_visible
        # Extra haystack per option value (e.g. a session's last prompt when the
        # row only shows its first): searched, never rendered.
        self._search_texts = dict(search_texts or {})
        # Per-value detail line shown under the list for the highlighted row.
        self._details = dict(details or {})
        self._matches: list[tuple[str, str]] = list(options)

    def compose(self) -> ComposeResult:
        with self._dialog():
            yield Static(self._title, id="dialog-title")
            with Horizontal(id="search-row"):
                yield Static("Search: ", id="search-label")
                yield Input(placeholder="", id="dialog-filter")
            yield OptionList(id="dialog-options")
            yield Static("", id="dialog-detail")
            yield Static("", id="dialog-hint")

    def on_mount(self) -> None:
        self._refilter("")
        self.query_one("#dialog-filter", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "dialog-filter":
            self._refilter(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "dialog-filter":
            event.stop()
            self._accept()

    def _refilter(self, query: str) -> None:
        needle = query.strip().lower()
        if needle:
            self._matches = [
                (value, label)
                for value, label in self._options
                if needle in label.lower()
                or needle in value.lower()
                or needle in self._search_texts.get(value, "").lower()
            ]
        else:
            self._matches = list(self._options)
        option_list = self.query_one("#dialog-options", OptionList)
        option_list.clear_options()
        option_list.add_options([Option(label, id=value) for value, label in self._matches])
        if self._matches:
            index = 0
            if self._current and not needle:
                for i, (value, _label) in enumerate(self._matches):
                    if value == self._current:
                        index = i
                        break
            option_list.highlighted = index
        self._sync_detail()
        hint = self.query_one("#dialog-hint", Static)
        if self._matches:
            hint.update(self._NAV_HINT)
        elif needle and self._allow_custom:
            hint.update(f"Keyboard: enter Use '{query.strip()}'  esc Cancel")
        else:
            hint.update("No matching options · esc Cancel")

    def _sync_detail(self) -> None:
        """Show the highlighted option's detail line (if the caller supplied one)."""
        try:
            detail = self.query_one("#dialog-detail", Static)
        except Exception:
            return
        if not self._details:
            detail.update("")
            return
        option_list = self.query_one("#dialog-options", OptionList)
        index = option_list.highlighted
        value = self._matches[index][0] if index is not None and 0 <= index < len(self._matches) else ""
        detail.update(self._details.get(value, "") if value else "")

    def _accept(self) -> None:
        option_list = self.query_one("#dialog-options", OptionList)
        if self._matches:
            index = option_list.highlighted
            if index is None or index >= len(self._matches):
                index = 0
            self.dismiss(self._matches[index][0])
            return
        query = self.query_one("#dialog-filter", Input).value.strip()
        if self._allow_custom and query:
            self.dismiss(query)
        else:
            self.dismiss(None)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option.id)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        del event
        self._sync_detail()

    def on_key(self, event: events.Key) -> None:
        # The search Input keeps focus (typing filters), so navigation keys
        # arrive here via bubbling rather than at the OptionList. Intercept the
        # full set the list itself would handle, not just up/down.
        actions = {
            "up": "action_cursor_up",
            "down": "action_cursor_down",
            "home": "action_first",
            "end": "action_last",
            "pageup": "action_page_up",
            "pagedown": "action_page_down",
        }
        action_name = actions.get(event.key)
        if action_name is None:
            return
        if self._matches:
            option_list = self.query_one("#dialog-options", OptionList)
            getattr(option_list, action_name)()
            self._sync_detail()
        event.stop()
        event.prevent_default()


class TextPrompt(_ModalBase):
    """Single-line text prompt, optionally masked for secrets."""

    DEFAULT_CSS = """
    TextPrompt {
        align: left top;
        background: ansi_default;
        color: ansi_default;
    }
    TextPrompt:inline {
        height: auto;
        border: none;
    }
    TextPrompt #dialog {
        width: 100%;
        height: auto;
        border-top: solid $panel;
        background: ansi_default;
        color: ansi_default;
        padding: 1 2 0 2;
    }
    TextPrompt #dialog-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    TextPrompt #dialog-hint {
        color: $text-muted;
        margin-top: 1;
    }
    TextPrompt Input {
        border: none;
        padding: 0;
        background: ansi_default;
        color: ansi_default;
    }
    """

    def __init__(self, label: str, *, secret: bool = False, default: str = "") -> None:
        super().__init__()
        self._label = label.rstrip()
        self._secret = secret
        self._default = default

    def compose(self) -> ComposeResult:
        yield self._dialog(
            Static(self._label, id="dialog-title"),
            Input(value=self._default, password=self._secret, id="dialog-value"),
            Static("Keyboard: enter Confirm  esc Cancel", id="dialog-hint"),
        )

    def on_mount(self) -> None:
        field = self.query_one("#dialog-value", Input)
        field.focus()
        field.cursor_position = len(field.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss(event.input.value.strip())


class ThemePicker(_ModalBase):
    """Theme picker that previews each theme live while the list is highlighted."""

    DEFAULT_CSS = """
    ThemePicker {
        align: left top;
        background: ansi_default;
        color: ansi_default;
    }
    ThemePicker:inline {
        height: auto;
        border: none;
    }
    ThemePicker #dialog {
        width: 100%;
        height: auto;
        border-top: solid $panel;
        background: ansi_default;
        color: ansi_default;
        padding: 1 2 0 2;
    }
    ThemePicker #dialog-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    ThemePicker #dialog-hint {
        color: $text-muted;
        margin-top: 1;
    }
    ThemePicker OptionList {
        height: auto;
        max-height: 16;
        border: none;
        background: ansi_default;
        color: ansi_default;
    }
    """

    def __init__(self, current: str) -> None:
        super().__init__()
        self._current = current
        self._original = current
        self._names = theme_names()

    def compose(self) -> ComposeResult:
        yield self._dialog(
            Static("Theme", id="dialog-title"),
            OptionList(
                *[
                    Option(f"{name}  · terminal palette" if uses_terminal_palette(name) else name, id=name)
                    for name in self._names
                ],
                id="dialog-options",
            ),
            Static(
                "Keyboard: ↑/↓ Preview  enter Select  esc Revert",
                id="dialog-hint",
            ),
        )

    def on_mount(self) -> None:
        option_list = self.query_one("#dialog-options", OptionList)
        if self._current in self._names:
            option_list.highlighted = self._names.index(self._current)
        option_list.focus()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option.id:
            self.app.theme = event.option.id

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.app.theme = self._original
        self.dismiss(None)


class _ModalHost(StdoutInlineMixin, App[Any]):
    """Throwaway inline app used when no dock is running (e.g. the provider login prompt)."""

    def __init__(self, screen: ModalScreen[Any]) -> None:
        super().__init__()
        self._screen_obj = screen
        register_themes(self)
        self.theme = theme_name()
        self.ansi_color = True
        set_active_palette(palette_for(self.current_theme))

    def on_mount(self) -> None:
        self.push_screen(self._screen_obj, callback=self._finished)

    def _finished(self, value: Any) -> None:
        self.exit(value)


def run_standalone(screen: ModalScreen[Any]) -> Any:
    """Run a modal in a throwaway inline app (sync callers)."""
    return _ModalHost(screen).run(inline=True, mouse=mouse_enabled())


async def run_standalone_async(screen: ModalScreen[Any]) -> Any:
    """Run a modal in a throwaway inline app from a running event loop (line REPL)."""
    return await _ModalHost(screen).run_async(inline=True, mouse=mouse_enabled())
