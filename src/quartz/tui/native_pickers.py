"""Form, model-effort, and command-palette modals for NativeDock."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from rich.style import Style
from rich.text import Text

from quartz.tui.native_editor import TextBuffer
from quartz.tui.native_keys import InputEvent, KeyEvent
from quartz.tui.native_modals import FormField, NativeModal, _chevron_rows, _modal_frame
from quartz.tui.palette import active_palette


class NativeFormPrompt(NativeModal):
    """Flat multi-field inline form modal."""

    def __init__(self, title: str, fields: Sequence[FormField]) -> None:
        super().__init__()
        self._title = title
        self._fields = list(fields)
        self._buffers = [
            TextBuffer(f.default, multiline=False, password=f.secret, placeholder=f.placeholder) for f in self._fields
        ]
        self._active = 0
        self._error = ""

    def handle_event(self, event: InputEvent) -> None:
        if isinstance(event, KeyEvent):
            if event.key in ("escape", "ctrl+c"):
                self.dismiss(None)
                return
            if event.key in ("up", "shift+tab"):
                self._active = (self._active - 1) % max(1, len(self._fields))
                return
            if event.key in ("down", "tab"):
                self._active = (self._active + 1) % max(1, len(self._fields))
                return
            if event.key == "enter":
                if self._active < len(self._fields) - 1:
                    self._active += 1
                    return
                self._submit()
                return
        if self._buffers and self._buffers[self._active].handle_edit_event(event):
            self._error = ""

    def _submit(self) -> None:
        values: dict[str, str] = {}
        for idx, field in enumerate(self._fields):
            val = self._buffers[idx].text.strip()
            if field.required and not val:
                self._error = f"{field.label} is required."
                self._active = idx
                return
            values[field.key] = val
        self.dismiss(values)

    def render(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        inner_w = max(12, width - 4)
        label_w = max((len(f.label) for f in self._fields), default=8) + 2
        pal = active_palette()
        body: list[Text] = []
        cursor_pos = (0, 0)
        for idx, field in enumerate(self._fields):
            sel = idx == self._active
            prefix = f"{'> ' if sel else '  '}{field.label:<{label_w}}"
            ed = self._buffers[idx].render(max(8, inner_w - len(prefix)))
            line = Text()
            line.append(prefix, style=pal.accent if sel else "")
            line.append_text(ed.lines[0])
            body.append(line)
            if sel:
                cursor_pos = (idx, len(prefix) + ed.cursor[1])
        if self._error:
            body.append(Text(""))
            body.append(Text(self._error, style=pal.error))
        return _modal_frame(
            self._title,
            body,
            "Keyboard: ↑/↓/tab Field  enter Next/Save  esc Cancel",
            width,
            cursor_in_body=cursor_pos,
        )


class NativeModelPicker(NativeModal):
    """Searchable model picker with inline ←/→ reasoning-effort cycling."""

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
        self._filter = TextBuffer("", multiline=False)
        self._matches: list[str] = []
        self._cursor = 0
        self._efforts: list[str] = []
        self._effort_idx = 0
        self._chosen_effort: dict[str, str] = {}
        self._refilter()

    def _active_model(self) -> str | None:
        if self._matches:
            return self._matches[self._cursor]
        q = self._filter.text.strip()
        return q if (self._allow_custom and q) else None

    def _sync_effort(self) -> None:
        model = self._active_model()
        if not model:
            self._efforts = []
            self._effort_idx = 0
            return
        self._efforts = list(self._efforts_for(model))
        if not self._efforts:
            self._effort_idx = 0
            return
        chosen = self._chosen_effort.get(model) or self._default_effort_for(model)
        self._effort_idx = self._efforts.index(chosen) if chosen in self._efforts else 0

    def _refilter(self) -> None:
        needle = self._filter.text.strip().lower()
        self._matches = [m for m in self._models if needle in m.lower()] if needle else list(self._models)
        self._cursor = 0
        if self._current_model and not needle and self._current_model in self._matches:
            self._cursor = self._matches.index(self._current_model)
        self._sync_effort()

    def handle_event(self, event: InputEvent) -> None:
        if isinstance(event, KeyEvent):
            if event.key in ("escape", "ctrl+c"):
                self.dismiss(None)
                return
            if event.key == "enter":
                self._accept()
                return
            if event.key == "tab" and self._efforts:
                self._cycle_effort(1)
                return
            if event.key == "shift+tab" and self._efforts:
                self._cycle_effort(-1)
                return
            if event.key in ("left", "right") and self._efforts and not self._filter.text:
                self._cycle_effort(-1 if event.key == "left" else 1)
                return
            if self._matches and self._move_cursor(event.key):
                return
        if self._filter.handle_edit_event(event):
            self._refilter()

    def _accept(self) -> None:
        model = self._active_model()
        if not model:
            self.dismiss(None)
            return
        effort = self._efforts[self._effort_idx] if self._efforts else self._default_effort_for(model)
        self.dismiss((model, effort))

    def _cycle_effort(self, delta: int) -> None:
        self._effort_idx = (self._effort_idx + delta) % len(self._efforts)
        model = self._active_model()
        if model:
            self._chosen_effort[model] = self._efforts[self._effort_idx]

    def _move_cursor(self, key: str) -> bool:
        n = len(self._matches)
        deltas = {"up": -1, "ctrl+p": -1, "down": 1, "ctrl+n": 1}
        if key in deltas:
            self._cursor = (self._cursor + deltas[key]) % n
        elif key == "pageup":
            self._cursor = max(0, self._cursor - 12)
        elif key == "pagedown":
            self._cursor = min(n - 1, self._cursor + 12)
        else:
            return False
        self._sync_effort()
        return True

    def render(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        inner_w = max(10, width - 4)
        prefix = "Search: "
        ed = self._filter.render(max(8, inner_w - len(prefix)))
        search_line = Text()
        search_line.append(prefix, style="dim")
        search_line.append_text(ed.lines[0])
        body: list[Text] = [search_line, Text("")]
        body.extend(
            _chevron_rows(
                [(m, "") for m in self._matches], self._cursor, empty_text="No matching models.", max_visible=12
            )
        )
        if self._efforts:
            effort_line = Text("Effort: ", style="dim")
            pal = active_palette()
            for idx, eff in enumerate(self._efforts):
                if idx:
                    effort_line.append("  ")
                style = Style(reverse=True) + pal.accent if idx == self._effort_idx else Style(dim=True)
                effort_line.append(f" {eff} ", style=style)
            body.append(Text(""))
            body.append(effort_line)
        return _modal_frame(
            self._title,
            body,
            "Keyboard: ↑/↓ Model  ←/→ Effort  enter Select  esc Cancel",
            width,
            cursor_in_body=(0, len(prefix) + ed.cursor[1]),
        )


class NativeCommandPalette(NativeModal):
    """Fuzzy command palette (Ctrl+Shift+P) over COMMAND_REGISTRY and discovered skills."""

    def __init__(self, cwd: Path | None = None) -> None:
        super().__init__()
        self._title = "Commands"
        from quartz.core.commands import COMMAND_REGISTRY
        from quartz.core.prompt import skill_slash_commands

        builtins = [(cmd.name, cmd.description) for cmd in COMMAND_REGISTRY.list_commands()]
        self._display_by_name: dict[str, str] = {
            cmd.name: f"{cmd.name} {cmd.usage}".strip() for cmd in COMMAND_REGISTRY.list_commands()
        }
        builtin_lower = {name.lower() for name, _ in builtins}
        skills = [
            (name, desc) for name, desc in skill_slash_commands(cwd=cwd).items() if name.lower() not in builtin_lower
        ]
        self._all = [*builtins, *skills]
        self._filter = TextBuffer("", multiline=False)
        self._matches = list(self._all)
        self._cursor = 0

    def _refilter(self) -> None:
        needle = self._filter.text.strip().lower()
        if not needle:
            self._matches = list(self._all)
        else:
            self._matches = [
                (name, desc)
                for name, desc in self._all
                if needle in self._display_by_name.get(name, name).lower() or needle in desc.lower()
            ]
        self._cursor = 0

    def handle_event(self, event: InputEvent) -> None:
        if isinstance(event, KeyEvent):
            if event.key in ("escape", "ctrl+c"):
                self.dismiss(None)
                return
            if event.key == "enter":
                self.dismiss(self._matches[self._cursor][0] if self._matches else None)
                return
            if self._matches and event.key in ("up", "ctrl+p"):
                self._cursor = (self._cursor - 1) % len(self._matches)
                return
            if self._matches and event.key in ("down", "ctrl+n"):
                self._cursor = (self._cursor + 1) % len(self._matches)
                return
        if self._filter.handle_edit_event(event):
            self._refilter()

    def render(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        inner_w = max(10, width - 4)
        prefix = "Search: "
        ed = self._filter.render(max(8, inner_w - len(prefix)))
        search_line = Text()
        search_line.append(prefix, style="dim")
        search_line.append_text(ed.lines[0])
        body: list[Text] = [search_line, Text("")]
        rows = [(self._display_by_name.get(name, name), desc) for name, desc in self._matches]
        body.extend(_chevron_rows(rows, self._cursor, empty_text="No matching commands.", max_visible=12))
        return _modal_frame(
            self._title,
            body,
            "Keyboard: ↑/↓ Navigate  enter Run  esc Cancel",
            width,
            cursor_in_body=(0, len(prefix) + ed.cursor[1]),
        )
