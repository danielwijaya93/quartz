"""Modal screens and the blocking bridge used by synchronous slash commands."""

from __future__ import annotations

from typing import Any, ClassVar

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from quartz.tui.palette import palette_for, register_themes, set_active_palette, theme_names, uses_terminal_palette
from quartz.tui.textual_support import StdoutInlineMixin, mouse_enabled, theme_name


class _ModalBase(ModalScreen[str | None]):
    """Common Esc/Ctrl+C cancel behavior and the dialog frame."""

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
        align: center middle;
        background: $surface;
    }
    OptionPicker #dialog {
        width: 90%;
        max-width: 76;
        height: auto;
        max-height: 90%;
        border: round $accent;
        background: $surface;
        padding: 0 1;
    }
    OptionPicker #dialog-title {
        text-style: bold;
        color: $accent;
    }
    OptionPicker #dialog-hint {
        color: $text-muted;
    }
    OptionPicker OptionList {
        height: auto;
        max-height: 14;
        background: $surface;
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
            Static(f" {self._title}", id="dialog-title"),
            OptionList(
                *[Option(label, id=value) for value, label in self._options],
                id="dialog-options",
            ),
            Static(" ↑/↓ to move · Enter to select · Esc to cancel", id="dialog-hint"),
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
        align: center middle;
        background: $surface;
    }
    SearchablePicker #dialog {
        width: 90%;
        max-width: 76;
        height: auto;
        max-height: 90%;
        border: round $accent;
        background: $surface;
        padding: 0 1;
    }
    SearchablePicker #dialog-title {
        text-style: bold;
        color: $accent;
    }
    SearchablePicker #dialog-hint {
        color: $text-muted;
    }
    SearchablePicker OptionList {
        height: auto;
        max-height: 14;
        background: $surface;
    }
    SearchablePicker Input {
        border: none;
        background: $surface;
    }
    """

    def __init__(
        self,
        title: str,
        options: list[tuple[str, str]],
        current: str | None = None,
        *,
        allow_custom: bool = True,
        max_visible: int = 15,
    ) -> None:
        super().__init__()
        self._title = title
        self._options = options
        self._current = current
        self._allow_custom = allow_custom
        self._max_visible = max_visible
        self._matches: list[tuple[str, str]] = list(options)

    def compose(self) -> ComposeResult:
        yield self._dialog(
            Static(f" {self._title}", id="dialog-title"),
            Input(placeholder="Type to filter...", id="dialog-filter"),
            OptionList(id="dialog-options"),
            Static("", id="dialog-hint"),
        )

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
                if needle in label.lower() or needle in value.lower()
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
        hint = self.query_one("#dialog-hint", Static)
        if self._matches:
            hint.update(" ↑/↓ to move · Enter to select · Esc to cancel")
        elif needle and self._allow_custom:
            hint.update(f" Enter to use: {query.strip()}")
        else:
            hint.update(" No matching options · Esc to cancel")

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

    def key_up(self, event: Any) -> None:
        option_list = self.query_one("#dialog-options", OptionList)
        if self._matches:
            option_list.action_cursor_up()
        event.stop()

    def key_down(self, event: Any) -> None:
        option_list = self.query_one("#dialog-options", OptionList)
        if self._matches:
            option_list.action_cursor_down()
        event.stop()


class TextPrompt(_ModalBase):
    """Single-line text prompt, optionally masked for secrets."""

    DEFAULT_CSS = """
    TextPrompt {
        align: center middle;
        background: $surface;
    }
    TextPrompt #dialog {
        width: 90%;
        max-width: 76;
        height: auto;
        border: round $accent;
        background: $surface;
        padding: 0 1;
    }
    TextPrompt #dialog-title {
        text-style: bold;
        color: $accent;
    }
    TextPrompt #dialog-hint {
        color: $text-muted;
    }
    TextPrompt Input {
        border: none;
        background: $surface;
    }
    """

    def __init__(self, label: str, *, secret: bool = False, default: str = "") -> None:
        super().__init__()
        self._label = label.rstrip()
        self._secret = secret
        self._default = default

    def compose(self) -> ComposeResult:
        yield self._dialog(
            Static(f" {self._label}", id="dialog-title"),
            Input(value=self._default, password=self._secret, id="dialog-value"),
            Static(" Enter to confirm · Esc to cancel", id="dialog-hint"),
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
        align: center middle;
        background: $surface;
    }
    ThemePicker #dialog {
        width: 90%;
        max-width: 76;
        height: auto;
        max-height: 90%;
        border: round $accent;
        background: $surface;
        padding: 0 1;
    }
    ThemePicker #dialog-title {
        text-style: bold;
        color: $accent;
    }
    ThemePicker #dialog-hint {
        color: $text-muted;
    }
    ThemePicker OptionList {
        height: auto;
        max-height: 16;
        background: $surface;
    }
    """

    def __init__(self, current: str) -> None:
        super().__init__()
        self._current = current
        self._original = current
        self._names = theme_names()

    def compose(self) -> ComposeResult:
        yield self._dialog(
            Static(" Theme", id="dialog-title"),
            OptionList(
                *[
                    Option(f"{name}  · terminal palette" if uses_terminal_palette(name) else name, id=name)
                    for name in self._names
                ],
                id="dialog-options",
            ),
            Static(
                " ↑/↓ previews · Enter keeps · Esc reverts\n"
                " quartz-ansi uses your terminal's palette; colour themes bring their own",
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


class _ModalHost(StdoutInlineMixin, App[str | None]):
    """Throwaway inline app used when no dock is running (e.g. the provider login prompt)."""

    def __init__(self, screen: ModalScreen[str | None]) -> None:
        super().__init__()
        self._screen_obj = screen
        register_themes(self)
        self.theme = theme_name()
        set_active_palette(palette_for(self.current_theme))

    def on_mount(self) -> None:
        self.push_screen(self._screen_obj, callback=self._finished)

    def _finished(self, value: str | None) -> None:
        self.exit(value)


def run_standalone(screen: ModalScreen[str | None]) -> str | None:
    return _ModalHost(screen).run(inline=True, mouse=mouse_enabled())


def run_standalone_option_picker(title: str, options: list[tuple[str, str]], current: str | None) -> str | None:
    return run_standalone(OptionPicker(title, options, current))


def run_standalone_searchable_picker(
    title: str,
    options: list[tuple[str, str]],
    current: str | None,
    *,
    allow_custom: bool = True,
    max_visible: int = 15,
) -> str | None:
    return run_standalone(
        SearchablePicker(
            title,
            options,
            current,
            allow_custom=allow_custom,
            max_visible=max_visible,
        )
    )


def run_standalone_text_prompt(label: str, *, secret: bool = False, default: str = "") -> str | None:
    return run_standalone(TextPrompt(label, secret=secret, default=default))


def run_standalone_theme_picker(current: str) -> str | None:
    return run_standalone(ThemePicker(current))
