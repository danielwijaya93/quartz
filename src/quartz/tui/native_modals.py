"""Flat borderless inline modals for NativeDock (zero Textual dependency)."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Sequence
from typing import Any

from rich.text import Text

from quartz.tui.native_editor import TextBuffer
from quartz.tui.native_keys import InputEvent, KeyEvent
from quartz.tui.native_renderer import render_rich_lines
from quartz.tui.palette import (
    active_palette,
    native_theme_names,
    palette_for_name,
    set_active_palette,
    uses_terminal_palette,
)

_LABEL_MIN_WIDTH = 22


@dataclasses.dataclass(frozen=True)
class FormField:
    """One single-line input field inside a flat inline form prompt."""

    key: str
    label: str
    placeholder: str = ""
    default: str = ""
    secret: bool = False
    required: bool = True


def _normalize_option(item: tuple[str, str] | tuple[str, str, str]) -> tuple[str, str, str]:
    if len(item) == 3:
        return item[0], item[1], item[2]
    return item[0], item[1], ""


def _detail_style(detail: str, *, selected: bool) -> str:
    lower = detail.lower()
    if "logged in" in lower or lower in ("enabled", "on"):
        return "bold green" if selected else "green"
    if "not configured" in lower or lower in ("disabled", "off"):
        return "bold yellow" if selected else "dim"
    return "bold" if selected else "dim"


def _modal_frame(
    title: str,
    body_lines: list[Text],
    hint: str,
    width: int,
    *,
    cursor_in_body: tuple[int, int] | None = None,
) -> tuple[list[str], tuple[int, int] | None]:
    """Wrap modal body lines in Quartz's flat borderless inline frame."""
    pal = active_palette()
    top_rule = Text("─" * max(1, width), style="dim")
    title_line = Text("  ")
    title_line.append(title, style=pal.accent)
    out_rich: list[Text] = [top_rule, title_line, Text("")]
    body_start_row = len(out_rich)
    for line in body_lines:
        prefixed = Text("  ")
        prefixed.append_text(line)
        out_rich.append(prefixed)
    if hint:
        out_rich.append(Text(""))
        hint_line = Text("  ")
        hint_line.append(hint, style="dim")
        out_rich.append(hint_line)

    ansi_lines: list[str] = []
    body_row_offsets: list[int] = []
    for idx, item in enumerate(out_rich):
        if idx >= body_start_row and idx < body_start_row + len(body_lines):
            body_row_offsets.append(len(ansi_lines))
        rendered = render_rich_lines(item, width)
        if rendered:
            ansi_lines.extend(rendered)
        else:
            ansi_lines.append("")

    cursor: tuple[int, int] | None = None
    if cursor_in_body is not None:
        b_row = max(0, cursor_in_body[0])
        row = body_row_offsets[b_row] if b_row < len(body_row_offsets) else body_start_row + b_row
        cursor = (row, 2 + cursor_in_body[1])
    return ansi_lines, cursor


def _chevron_rows(
    rows: Sequence[tuple[str, str]],
    cursor: int,
    *,
    empty_text: str,
    max_visible: int = 15,
) -> list[Text]:
    if not rows:
        return [Text(f"  {empty_text}", style="dim")]
    total = len(rows)
    window = min(max_visible, total)
    half = window // 2
    start = max(0, min(cursor - half, total - window))
    end = min(total, start + window)

    has_details = any(detail for _label, detail in rows)
    label_w = max(_LABEL_MIN_WIDTH, max(len(label) for label, _d in rows) + 3) if has_details else 0
    pal = active_palette()
    out: list[Text] = []
    for idx in range(start, end):
        label, detail = rows[idx]
        sel = idx == cursor
        t = Text()
        t.append("> " if sel else "  ", style=pal.accent if sel else "")
        col = f"{label:<{label_w}}" if has_details else label
        t.append(col, style=pal.accent if sel else "")
        if detail:
            t.append(detail, style=_detail_style(detail, selected=sel))
        out.append(t)
    if end < total:
        out.append(Text(f"  ↓ {total - end} more", style="dim"))
    return out


class NativeModal:
    """Base class for inline native modals."""

    _title: str = ""

    def __init__(self) -> None:
        self._future: asyncio.Future[Any] | None = None
        self._done = False
        self._result: Any = None
        self._host: Any = None

    def attach(self, host: Any, loop: asyncio.AbstractEventLoop) -> asyncio.Future[Any]:
        self._host = host
        self._future = loop.create_future()
        if self._done and not self._future.done():
            self._future.set_result(self._result)
        return self._future

    def dismiss(self, value: Any = None) -> None:
        if self._done:
            return
        self._done = True
        self._result = value
        if self._future is not None and not self._future.done():
            self._future.set_result(value)

    def on_tick(self) -> bool:
        return False

    def handle_event(self, event: InputEvent) -> None:
        if isinstance(event, KeyEvent) and event.key in ("escape", "ctrl+c"):
            self.dismiss(None)

    def render(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        return _modal_frame(self._title, [], "", width)


class NativeOptionPicker(NativeModal):
    """Flat borderless arrow-key option picker."""

    def __init__(
        self,
        title: str,
        options: Sequence[tuple[str, str] | tuple[str, str, str]],
        current: str | None = None,
    ) -> None:
        super().__init__()
        self._title = title
        self._options = [_normalize_option(item) for item in options]
        self._cursor = 0
        if current:
            for i, (value, _label, _detail) in enumerate(self._options):
                if value == current:
                    self._cursor = i
                    break

    def handle_event(self, event: InputEvent) -> None:
        if not isinstance(event, KeyEvent):
            return
        if event.key in ("escape", "ctrl+c"):
            self.dismiss(None)
            return
        if not self._options:
            return
        n = len(self._options)
        if event.key == "enter":
            self.dismiss(self._options[self._cursor][0])
            return
        moves = {
            "up": (self._cursor - 1) % n,
            "ctrl+p": (self._cursor - 1) % n,
            "down": (self._cursor + 1) % n,
            "ctrl+n": (self._cursor + 1) % n,
            "home": 0,
            "end": n - 1,
        }
        if event.key in moves:
            self._cursor = moves[event.key]

    def render(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        rows = [(label, detail) for _v, label, detail in self._options]
        body = _chevron_rows(rows, self._cursor, empty_text="No options available.")
        return _modal_frame(
            self._title,
            body,
            "Keyboard: ↑/↓ Navigate  enter Select  esc Cancel",
            width,
        )


class NativeThemePicker(NativeModal):
    """Flat theme picker with live palette preview and revert on cancel."""

    def __init__(self, current: str) -> None:
        super().__init__()
        self._title = "Theme"
        self._original = current
        self._names = native_theme_names()
        self._cursor = self._names.index(current) if current in self._names else 0

    def _preview(self) -> None:
        name = self._names[self._cursor]
        set_active_palette(palette_for_name(name))
        if self._host is not None and hasattr(self._host, "_theme_name"):
            self._host._theme_name = name

    def handle_event(self, event: InputEvent) -> None:
        if not isinstance(event, KeyEvent):
            return
        if event.key in ("escape", "ctrl+c"):
            set_active_palette(palette_for_name(self._original))
            if self._host is not None and hasattr(self._host, "_theme_name"):
                self._host._theme_name = self._original
            self.dismiss(None)
            return
        if not self._names:
            return
        if event.key in ("up", "ctrl+p"):
            self._cursor = (self._cursor - 1) % len(self._names)
            self._preview()
        elif event.key in ("down", "ctrl+n"):
            self._cursor = (self._cursor + 1) % len(self._names)
            self._preview()
        elif event.key == "home":
            self._cursor = 0
            self._preview()
        elif event.key == "end":
            self._cursor = len(self._names) - 1
            self._preview()
        elif event.key == "enter":
            self.dismiss(self._names[self._cursor])

    def render(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        pal = active_palette()
        body: list[Text] = []
        preview = Text()
        preview.append("❯ ", style=pal.accent)
        preview.append("user prompt", style=pal.accent)
        preview.append("  ·  ", style=pal.muted)
        preview.append("model · effort", style=pal.accent)
        body.append(preview)
        body.append(Text(""))

        if not self._names:
            body.append(Text("No themes available.", style=pal.muted))
        else:
            total = len(self._names)
            window = min(13, total)
            half = window // 2
            start = max(0, min(self._cursor - half, total - window))
            end = min(total, start + window)
            max_name = max(len(name) for name in self._names)
            for idx in range(start, end):
                name = self._names[idx]
                sel = idx == self._cursor
                item_pal = palette_for_name(name)
                row = Text()
                row.append("> " if sel else "  ", style=pal.accent if sel else "")
                row.append("■ ", style=item_pal.accent)
                row.append(name.ljust(max_name), style=pal.accent if sel else "")
                if uses_terminal_palette(name):
                    row.append("  terminal palette", style=pal.muted)
                body.append(row)
            if end < total:
                body.append(Text(f"  ↓ {total - end} more", style="dim"))
        return _modal_frame(
            self._title,
            body,
            "Keyboard: ↑/↓ Preview  enter Select  esc Revert",
            width,
        )


class NativeSearchablePicker(NativeModal):
    """Filter-as-you-type picker with optional custom value submission."""

    def __init__(
        self,
        title: str,
        options: list[tuple[str, str]],
        current: str | None = None,
        *,
        allow_custom: bool = True,
        max_visible: int = 14,
        search_texts: dict[str, str] | None = None,
        details: dict[str, str] | None = None,
    ) -> None:
        super().__init__()
        self._title = title
        self._options = options
        self._current = current
        self._allow_custom = allow_custom
        self._max_visible = max_visible
        self._search_texts = dict(search_texts or {})
        self._details = dict(details or {})
        self._filter = TextBuffer("", multiline=False)
        self._matches: list[tuple[str, str]] = []
        self._cursor = 0
        self._refilter()

    def _refilter(self) -> None:
        needle = self._filter.text.strip().lower()
        if needle:
            self._matches = [
                (v, lbl)
                for v, lbl in self._options
                if needle in lbl.lower() or needle in v.lower() or needle in self._search_texts.get(v, "").lower()
            ]
        else:
            self._matches = list(self._options)
        self._cursor = 0
        if self._current and not needle:
            for i, (v, _lbl) in enumerate(self._matches):
                if v == self._current:
                    self._cursor = i
                    break

    def handle_event(self, event: InputEvent) -> None:
        if isinstance(event, KeyEvent):
            if event.key in ("escape", "ctrl+c"):
                self.dismiss(None)
                return
            if event.key == "enter":
                self._accept()
                return
            if self._matches and self._handle_nav(event.key):
                return
        if self._filter.handle_edit_event(event):
            self._refilter()

    def _handle_nav(self, key: str) -> bool:
        n = len(self._matches)
        if key in ("up", "ctrl+p"):
            self._cursor = (self._cursor - 1) % n
        elif key in ("down", "ctrl+n"):
            self._cursor = (self._cursor + 1) % n
        elif key == "pageup":
            self._cursor = max(0, self._cursor - self._max_visible)
        elif key == "pagedown":
            self._cursor = min(n - 1, self._cursor + self._max_visible)
        else:
            return False
        return True

    def _accept(self) -> None:
        if self._matches:
            self.dismiss(self._matches[self._cursor][0])
            return
        query = self._filter.text.strip()
        self.dismiss(query if (self._allow_custom and query) else None)

    def render(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        inner_w = max(10, width - 4)
        prefix = "Search: "
        ed = self._filter.render(max(8, inner_w - len(prefix)))
        search_line = Text()
        search_line.append(prefix, style="dim")
        search_line.append_text(ed.lines[0])
        body: list[Text] = [search_line, Text("")]
        rows = [(lbl, "") for _v, lbl in self._matches]
        body.extend(_chevron_rows(rows, self._cursor, empty_text="No matching options.", max_visible=self._max_visible))
        if self._matches and self._details:
            val = self._matches[self._cursor][0]
            detail = self._details.get(val, "")
            if detail:
                body.append(Text(""))
                body.append(Text(detail, style="dim"))
        query = self._filter.text.strip()
        if self._matches:
            hint = "Keyboard: ↑/↓ Navigate  PgUp/PgDn Jump  enter Select  esc Cancel"
        elif query and self._allow_custom:
            hint = f"Keyboard: enter Use '{query}'  esc Cancel"
        else:
            hint = "No matching options · esc Cancel"
        return _modal_frame(self._title, body, hint, width, cursor_in_body=(0, len(prefix) + ed.cursor[1]))


class NativeTextPrompt(NativeModal):
    """Flat single-line text prompt (optionally password-masked)."""

    def __init__(
        self,
        label: str,
        *,
        secret: bool = False,
        default: str = "",
        title: str | None = None,
        placeholder: str = "",
        strip: bool = True,
    ) -> None:
        super().__init__()
        self._label = label.rstrip()
        self._title = (title or "").strip() or self._label
        self._has_separate_title = bool((title or "").strip())
        self._secret = secret
        self._strip = strip
        self._buf = TextBuffer(default, multiline=False, password=secret, placeholder=placeholder)

    def handle_event(self, event: InputEvent) -> None:
        if isinstance(event, KeyEvent):
            if event.key in ("escape", "ctrl+c"):
                if self._secret:
                    self._buf.clear()
                self.dismiss(None)
                return
            if event.key == "enter":
                value = self._buf.text.strip() if self._strip else self._buf.text
                if self._secret:
                    self._buf.clear()
                self.dismiss(value)
                return
        self._buf.handle_edit_event(event)

    def render(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        inner_w = max(10, width - 4)
        prefix = f"> {self._label.rstrip(':')}: " if self._has_separate_title else "> "
        ed = self._buf.render(max(8, inner_w - len(prefix)))
        line = Text()
        line.append(prefix, style=active_palette().accent)
        line.append_text(ed.lines[0])
        return _modal_frame(
            self._title,
            [line],
            "Keyboard: enter Confirm  esc Cancel",
            width,
            cursor_in_body=(0, len(prefix) + ed.cursor[1]),
        )


async def run_standalone_async(modal: NativeModal) -> Any:
    """Run a NativeModal inline without an active dock (e.g. ``quartz login`` / plain REPL)."""
    import sys

    if not sys.stdin.isatty():
        return None

    from quartz.tui.native_keys import KeyDecoder
    from quartz.tui.native_renderer import InlineRenderer
    from quartz.tui.native_terminal import TerminalSession, terminal_size

    loop = asyncio.get_running_loop()
    stream = sys.__stdout__ or sys.stdout
    renderer = InlineRenderer(stream)
    session = TerminalSession(stream)
    decoder = KeyDecoder()
    esc_timer: list[asyncio.TimerHandle | None] = [None]
    fut = modal.attach(None, loop)

    def _paint() -> None:
        cols, rows = terminal_size()
        width = max(20, cols)
        height = max(1, rows)
        lines, cursor = modal.render(width)
        renderer.paint(lines, cursor, width=width, height=height)

    def _flush_esc() -> None:
        esc_timer[0] = None
        for evt in decoder.flush_escape():
            modal.handle_event(evt)
        _paint()

    def _on_bytes(chunk: bytes) -> None:
        if not chunk:
            modal.dismiss(None)
            return
        if esc_timer[0] is not None:
            esc_timer[0].cancel()
            esc_timer[0] = None
        for evt in decoder.feed(chunk):
            modal.handle_event(evt)
        if decoder.has_pending_escape:
            esc_timer[0] = loop.call_later(0.03, _flush_esc)
        _paint()

    session.enter(loop, on_bytes=_on_bytes, on_resize=_paint)
    try:
        _paint()
        return await fut
    finally:
        if esc_timer[0] is not None:
            esc_timer[0].cancel()
        renderer.clear_region()
        session.leave(loop)


def run_standalone(modal: NativeModal) -> Any:
    """Synchronous wrapper for :func:`run_standalone_async`."""
    return asyncio.run(run_standalone_async(modal))
