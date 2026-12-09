"""Widgets for the inline Textual dock: input, completions, progress, divider, banner."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar

from rich.console import Group
from rich.style import Style
from rich.text import Text
from textual.binding import Binding
from textual.widgets import Static, TextArea

from quartz.tui.palette import active_palette

if TYPE_CHECKING:
    from quartz.tui.completion import Completion


class DockInput(TextArea):
    """Multi-line input that submits on Enter and reserves Ctrl+J for newlines.

    Editing keys stay with TextArea; the keys the dock owns (submit, history,
    completion cycling, abort) are bound here so modal screens keep their own
    bindings.
    """

    BINDINGS: ClassVar[list[Any]] = [
        Binding("tab", "complete_next", show=False),
        Binding("shift+tab", "complete_prev", show=False),
        Binding("up", "cursor_up_or_history", show=False),
        Binding("down", "cursor_down_or_history", show=False),
        Binding("ctrl+p", "cursor_up_or_history", show=False),
        Binding("ctrl+n", "cursor_down_or_history", show=False),
        Binding("ctrl+c", "interrupt", show=False),
        Binding("ctrl+d", "maybe_exit", show=False),
        Binding("ctrl+q", "toggle_submit_mode", show=False),
        Binding("escape", "escape", show=False),
        *[
            binding
            for binding in TextArea.BINDINGS
            if getattr(binding, "key", binding[0] if isinstance(binding, tuple) else "")
            not in {
                "up",
                "down",
                "ctrl+n",
                "ctrl+p",
                "ctrl+c,super+c",
                "delete,ctrl+d",
                "enter",
                "escape",
            }
        ],
    ]

    async def _on_key(self, event: Any) -> None:
        # Handled here rather than as a binding: priority bindings run before the
        # focused widget's queued keys, so a fast burst could submit stale text.
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            self.action_submit()
            return
        if event.key == "ctrl+j":
            event.stop()
            event.prevent_default()
            self.insert("\n")
            return
        await super()._on_key(event)

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("soft_wrap", True)
        kwargs.setdefault("show_line_numbers", False)
        kwargs.setdefault("highlight_cursor_line", False)
        kwargs.setdefault("tab_behavior", "focus")
        kwargs.setdefault("compact", True)
        super().__init__("", **kwargs)
        self.host: Any | None = None

    # -- host callbacks ---------------------------------------------------
    def action_submit(self) -> None:
        if self.host is not None:
            self.host.input_submit()

    def action_newline(self) -> None:
        self.insert("\n")

    def action_complete_next(self) -> None:
        if self.host is not None:
            self.host.cycle_completion(1)

    def action_complete_prev(self) -> None:
        if self.host is not None:
            self.host.cycle_completion(-1)

    def action_cursor_up_or_history(self) -> None:
        if self.host is not None and self.host.completions_visible():
            self.host.cycle_completion(-1)
            return
        row, _col = self.cursor_location
        if row == 0 and self.host is not None and self.host.history_prev():
            return
        self.action_cursor_up()

    def action_cursor_down_or_history(self) -> None:
        if self.host is not None and self.host.completions_visible():
            self.host.cycle_completion(1)
            return
        row, col = self.cursor_location
        last_row = self.document.line_count - 1
        if (
            row == last_row
            and col >= len(self.document.get_line(last_row))
            and self.host is not None
            and self.host.history_next()
        ):
            return
        self.action_cursor_down()

    def action_interrupt(self) -> None:
        if self.host is not None:
            self.host.handle_ctrl_c()

    def action_maybe_exit(self) -> None:
        if self.host is not None:
            self.host.handle_ctrl_d()

    def action_toggle_submit_mode(self) -> None:
        if self.host is not None:
            self.host.toggle_submit_mode()

    def action_escape(self) -> None:
        if self.host is not None:
            self.host.handle_escape()


def format_completion_rows(
    completions: list[Completion], selected: int | None, width: int
) -> Text:
    """Render up to 8 completion rows with the selected row highlighted full-width."""
    rows = Text()
    if not completions:
        return rows
    max_rows = min(8, len(completions))
    idx = -1 if selected is None else selected
    if idx < 0:
        start = 0
    else:
        half = max_rows // 2
        start = max(0, min(idx - half, len(completions) - max_rows))
    end = min(len(completions), start + max_rows)
    for pos, i in enumerate(range(start, end)):
        comp = completions[i]
        is_sel = i == idx
        prefix = "  "
        label = comp.display or comp.value
        meta = comp.meta
        available = max(1, width)
        line = f"{prefix}{label}"
        if meta:
            room = available - len(line) - 2
            if room > 3:
                trimmed = meta if len(meta) <= room else meta[: room - 1] + "…"
                line = f"{line}  {trimmed}"
        if len(line) > available:
            line = line[: available - 1] + "…"
        elif is_sel:
            line = line.ljust(available)
        if pos:
            rows.append("\n")
        rows.append(line, style=Style(reverse=True) + active_palette().accent if is_sel else "")
    if end < len(completions):
        rows.append("\n")
        rows.append(f"   ↓ {len(completions) - end} more", style="dim")
    return rows


def format_divider_text(
    *,
    width: int,
    running: bool,
    aborting: bool,
    submit_mode: str = "steer",
    queued_count: int = 0,
) -> Text:
    """Horizontal rule with contextual key hints."""
    queue_hint = f" · {queued_count} queued" if queued_count > 0 else ""
    if aborting:
        hint = " Aborting..."
    elif running:
        mode_hint = "Enter to queue" if submit_mode == "queue" else "Enter to steer"
        hint = f" Esc to abort · {mode_hint}{queue_hint}"
    else:
        # No idle hint: /help is discoverable via completion, and repeating it
        # on every idle frame is noise. The queued count still surfaces.
        hint = f" {queued_count} queued" if queued_count > 0 else ""
    text = Text()
    if len(hint) >= width:
        text.append(hint[:width], style="dim")
        return text
    text.append("─" * max(1, width - len(hint)), style="dim")
    text.append(hint, style="dim")
    return text


def _renderable_key(renderable: Any) -> Any:
    """Structural identity for a pane renderable, comparable across ticks.

    The dock rebuilds its panes' content on every 0.1 s tick and on every
    invalidate, so identity checks never hit. Rich's own Text equality is not
    enough either: it compares plain text and spans but ignores the base
    style, so a style-only change (dim -> red) would read as equal. The key
    therefore folds in plain text, base style, and span styles for Text, and
    recurses into Group renderables. Anything unrecognised falls back to the
    object itself, which only matches on identity.
    """
    if isinstance(renderable, Text):
        return (
            "text",
            renderable.plain,
            str(renderable.style),
            tuple((span.start, span.end, str(span.style)) for span in renderable._spans),
        )
    if isinstance(renderable, Group):
        return ("group", tuple(_renderable_key(child) for child in renderable.renderables))
    if isinstance(renderable, str):
        return ("str", renderable)
    if renderable is None:
        return None
    return ("other", id(renderable))


class _RenderableKeyMixin(Static):
    """Skip Static.update() when the new content is structurally unchanged.

    Static.update() repaints and can trigger layout; at the dock's 10 Hz tick
    most banner/divider/completion updates carry identical content. Callers
    funnel through show()/refresh_banner(), which now compare first.
    """

    _last_content_key: Any

    def _update_if_changed(self, renderable: Any) -> None:
        key = _renderable_key(renderable)
        if key == self._last_content_key:
            return
        self._last_content_key = key
        self.update(renderable)


class CompletionsPane(_RenderableKeyMixin):
    """Completion popup, hidden (zero height) when there is nothing to show."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._last_content_key: Any = _renderable_key("")

    def show(self, content: Text | None) -> None:
        self.display = content is not None
        self._update_if_changed(content if content is not None else "")


class ProgressPane(_RenderableKeyMixin):
    """Live turn progress (thinking, tool steps, background jobs)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._last_content_key: Any = _renderable_key("")

    def show(self, renderable: Any | None) -> None:
        self.display = renderable is not None
        self._update_if_changed(renderable if renderable is not None else "")


class DividerPane(_RenderableKeyMixin):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._last_content_key: Any = _renderable_key("")

    def show(self, text: Text) -> None:
        self._update_if_changed(text)


class BannerPane(_RenderableKeyMixin):
    def __init__(self, builder: Callable[[], Text], *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._builder = builder
        self._last_content_key: Any = _renderable_key("")

    def refresh_banner(self) -> None:
        self._update_if_changed(self._builder())
