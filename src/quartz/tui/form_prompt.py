"""Flat borderless multi-field inline form modal."""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import Any

from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.widgets import Input, Static

from quartz.tui.textual_modals import _ModalBase


class TextPrompt(_ModalBase):
    """Flat borderless single-line text prompt, optionally masked for secrets."""

    DEFAULT_CSS = """
    TextPrompt #prompt-row {
        height: 1;
    }
    TextPrompt #prompt-label {
        width: auto;
        color: $accent;
    }
    TextPrompt #dialog-value {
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
    """

    def __init__(
        self,
        label: str,
        *,
        secret: bool = False,
        default: str = "",
        title: str | None = None,
        placeholder: str = "",
    ) -> None:
        super().__init__()
        self._label = label.rstrip()
        self._title = (title or "").strip() or None
        self._secret = secret
        self._default = default
        self._placeholder = placeholder

    def compose(self) -> ComposeResult:
        heading = self._title or self._label
        row_prefix = f"> {self._label.rstrip(':')}: " if self._title else "> "
        with self._dialog():
            yield Static(heading, id="dialog-title")
            with Horizontal(id="prompt-row"):
                yield Static(Text(row_prefix, style="bold cyan"), id="prompt-label")
                yield Input(
                    value=self._default,
                    password=self._secret,
                    placeholder=self._placeholder,
                    id="dialog-value",
                )
            yield Static("Keyboard: enter Confirm  esc Cancel", id="dialog-hint")

    def on_mount(self) -> None:
        field = self.query_one("#dialog-value", Input)
        field.focus()
        field.cursor_position = len(field.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss(event.input.value.strip())


@dataclasses.dataclass(frozen=True)
class FormField:
    """One single-line input field inside a flat inline :class:`FormPrompt`."""

    key: str
    label: str
    placeholder: str = ""
    default: str = ""
    secret: bool = False
    required: bool = True


class FormPrompt(_ModalBase):
    """Flat borderless multi-field inline form (e.g. Custom OpenAI Base URL + API key)."""

    DEFAULT_CSS = """
    FormPrompt .form-row {
        height: 1;
    }
    FormPrompt .form-label {
        width: auto;
    }
    FormPrompt .form-input {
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
    FormPrompt #form-status {
        height: auto;
        display: none;
        margin-top: 1;
    }
    FormPrompt #form-status.visible {
        display: block;
    }
    """

    def __init__(self, title: str, fields: Sequence[FormField]) -> None:
        super().__init__()
        self._title = title
        self._fields = list(fields)
        self._active = 0
        self._label_width = max((len(f.label) for f in self._fields), default=8) + 2

    def compose(self) -> ComposeResult:
        with self._dialog():
            yield Static(self._title, id="dialog-title")
            for idx, field in enumerate(self._fields):
                with Horizontal(classes="form-row"):
                    yield Static("", id=f"label-{idx}", classes="form-label")
                    yield Input(
                        value=field.default,
                        password=field.secret,
                        placeholder=field.placeholder,
                        id=f"field-{field.key}",
                        classes="form-input",
                    )
            yield Static("", id="form-status")
            yield Static(
                "Keyboard: ↑/↓/tab Switch field  enter Confirm  esc Cancel",
                id="dialog-hint",
            )

    def on_mount(self) -> None:
        self._render_labels()
        self._focus_row(0)

    def _render_labels(self) -> None:
        for idx, field in enumerate(self._fields):
            label_widget = self.query_one(f"#label-{idx}", Static)
            active = idx == self._active
            prefix = "> " if active else "  "
            padded = f"{field.label:<{self._label_width}}"
            text = Text()
            if active:
                text.append(prefix, style="bold cyan")
                text.append(padded, style="bold cyan")
            else:
                text.append(prefix)
                text.append(padded, style="dim")
            label_widget.update(text)

    def _focus_row(self, index: int) -> None:
        if not self._fields:
            return
        self._active = index % len(self._fields)
        self._render_labels()
        field = self._fields[self._active]
        inp = self.query_one(f"#field-{field.key}", Input)
        inp.focus()
        inp.cursor_position = len(inp.value)

    def _fail(self, message: str) -> None:
        status = self.query_one("#form-status", Static)
        status.update(f"[red]{escape(message)}[/red]")
        status.add_class("visible")

    def _submit(self) -> None:
        values: dict[str, Any] = {}
        for idx, field in enumerate(self._fields):
            val = self.query_one(f"#field-{field.key}", Input).value.strip()
            if field.required and not val:
                self._fail(f"{field.label} cannot be empty.")
                self._focus_row(idx)
                return
            values[field.key] = val
        self.dismiss(values)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        for idx in range(self._active + 1, len(self._fields)):
            nxt = self._fields[idx]
            if nxt.required and not self.query_one(f"#field-{nxt.key}", Input).value.strip():
                self._focus_row(idx)
                return
        self._submit()

    def on_key(self, event: events.Key) -> None:
        if not self._fields:
            return
        if event.key in ("down", "tab"):
            self._focus_row(self._active + 1)
            event.stop()
            event.prevent_default()
        elif event.key in ("up", "shift+tab"):
            self._focus_row(self._active - 1)
            event.stop()
            event.prevent_default()
