"""Searchable model picker with inline ←/→ reasoning-effort cycling."""

from __future__ import annotations

from collections.abc import Callable

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from quartz.tui.textual_modals import _ModalBase


class ModelPicker(_ModalBase):
    """Searchable model picker with inline ←/→ reasoning-effort cycling."""

    DEFAULT_CSS = """
    ModelPicker {
        align: left top;
        background: ansi_default;
        color: ansi_default;
    }
    ModelPicker:inline {
        height: auto;
        border: none;
    }
    ModelPicker #dialog {
        width: 100%;
        height: auto;
        border-top: solid $panel;
        background: ansi_default;
        color: ansi_default;
        padding: 1 2 0 2;
    }
    ModelPicker #dialog-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    ModelPicker #search-row {
        height: 1;
        margin-bottom: 1;
    }
    ModelPicker #search-label {
        width: auto;
        color: $text-muted;
    }
    ModelPicker #dialog-filter {
        width: 40;
        height: 1;
        border: none;
        padding: 0;
        background: ansi_default;
        color: ansi_default;
        &:focus {
            border: none;
        }
    }
    ModelPicker OptionList {
        height: auto;
        max-height: 12;
        border: none;
        background: ansi_default;
        color: ansi_default;
        & > .option-list--option-highlighted {
            color: $block-cursor-blurred-foreground;
            background: $block-cursor-blurred-background;
            text-style: bold;
        }
    }
    ModelPicker #effort-bar {
        height: 1;
        margin-top: 1;
    }
    ModelPicker #dialog-hint {
        color: $text-muted;
        margin-top: 1;
    }
    """

    def __init__(
        self,
        title: str,
        models: list[str],
        *,
        efforts_for: Callable[[str], list[str]],
        default_effort_for: Callable[[str], str],
        current_model: str | None = None,
        allow_custom: bool = True,
    ) -> None:
        super().__init__()
        self._title = title
        self._models = list(models)
        self._efforts_for = efforts_for
        self._default_effort_for = default_effort_for
        self._current_model = current_model
        self._allow_custom = allow_custom
        self._matches: list[str] = list(models)
        self._efforts: list[str] = []
        self._effort_idx = 0
        self._chosen_effort_by_model: dict[str, str] = {}

    def compose(self) -> ComposeResult:
        with self._dialog():
            yield Static(self._title, id="dialog-title")
            with Horizontal(id="search-row"):
                yield Static("Search: ", id="search-label")
                yield Input(placeholder="", id="dialog-filter")
            yield OptionList(id="dialog-options")
            yield Static("", id="effort-bar")
            yield Static("", id="dialog-hint")

    def on_mount(self) -> None:
        self._refilter("")
        self.query_one("#dialog-filter", Input).focus()

    def _active_model(self) -> str | None:
        option_list = self.query_one("#dialog-options", OptionList)
        if self._matches:
            idx = option_list.highlighted
            if idx is None or idx >= len(self._matches):
                idx = 0
            return self._matches[idx]
        query = self.query_one("#dialog-filter", Input).value.strip()
        if self._allow_custom and query:
            return query
        return None

    def _sync_effort_for_active(self) -> None:
        model = self._active_model()
        bar = self.query_one("#effort-bar", Static)
        if not model:
            self._efforts = []
            self._effort_idx = 0
            bar.update("")
            return
        choices = list(self._efforts_for(model)) or ["medium"]
        self._efforts = choices
        preferred = self._chosen_effort_by_model.get(model) or self._default_effort_for(model)
        self._effort_idx = choices.index(preferred) if preferred in choices else 0
        self._render_effort_bar()

    def _render_effort_bar(self) -> None:
        bar = self.query_one("#effort-bar", Static)
        if not self._efforts:
            bar.update("")
            return
        text = Text("Reasoning effort: ", style="dim")
        for idx, effort in enumerate(self._efforts):
            if idx > 0:
                text.append("  ")
            if idx == self._effort_idx:
                text.append(f"[{effort}]", style="bold cyan")
            else:
                text.append(effort, style="dim")
        bar.update(text)

    def _cycle_effort(self, delta: int) -> None:
        if not self._efforts:
            return
        self._effort_idx = (self._effort_idx + delta) % len(self._efforts)
        model = self._active_model()
        if model:
            self._chosen_effort_by_model[model] = self._efforts[self._effort_idx]
        self._render_effort_bar()

    def _refilter(self, query: str) -> None:
        needle = query.strip().lower()
        if needle:
            self._matches = [m for m in self._models if needle in m.lower()]
        else:
            self._matches = list(self._models)
        option_list = self.query_one("#dialog-options", OptionList)
        option_list.clear_options()
        option_list.add_options([Option(m, id=m) for m in self._matches])
        if self._matches:
            index = 0
            if self._current_model and not needle and self._current_model in self._matches:
                index = self._matches.index(self._current_model)
            option_list.highlighted = index
        self._sync_effort_for_active()
        hint = self.query_one("#dialog-hint", Static)
        if self._matches:
            hint.update("Keyboard: ↑/↓ Navigate  home/end PgUp/PgDn Jump  ←/→ Effort  enter Select  esc Cancel")
        elif needle and self._allow_custom:
            hint.update(f"Keyboard: ←/→ Effort  enter Use '{query.strip()}'  esc Cancel")
        else:
            hint.update("No matching models · esc Cancel")

    def _accept(self) -> None:
        model = self._active_model()
        if not model:
            self.dismiss(None)
            return
        effort = self._efforts[self._effort_idx] if self._efforts else self._default_effort_for(model)
        self.dismiss((model, effort))

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "dialog-filter":
            self._refilter(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "dialog-filter":
            event.stop()
            self._accept()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        del event
        self._sync_effort_for_active()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._accept()

    def on_key(self, event: events.Key) -> None:
        option_list = self.query_one("#dialog-options", OptionList)
        nav_actions = {
            "up": "action_cursor_up",
            "down": "action_cursor_down",
            "home": "action_first",
            "end": "action_last",
            "pageup": "action_page_up",
            "pagedown": "action_page_down",
        }
        action_name = nav_actions.get(event.key)
        if action_name is not None:
            if self._matches:
                getattr(option_list, action_name)()
                self._sync_effort_for_active()
            event.stop()
            event.prevent_default()
        elif event.key == "left":
            self._cycle_effort(-1)
            event.stop()
            event.prevent_default()
        elif event.key == "right":
            self._cycle_effort(1)
            event.stop()
            event.prevent_default()
