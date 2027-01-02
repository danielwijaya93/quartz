"""Flicker-free inline ANSI renderer and scrollback bridge for NativeDock."""

from __future__ import annotations

import contextlib
import functools
import io
import threading
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, TextIO

from rich.cells import cell_len
from rich.color import ColorSystem
from rich.console import Console
from rich.style import Style
from rich.text import Text

from quartz.herdr import TERMINAL_WRITE_LOCK
from quartz.tui.palette import active_palette, rich_theme

_MAX_SCROLLBACK_ENTRIES = 500
_SYNC_BEGIN = "\x1b[?2026h"
_SYNC_END = "\x1b[?2026l"
_HIDE_CURSOR = "\x1b[?25l"
_SHOW_CURSOR = "\x1b[?25h"


@dataclass(frozen=True, slots=True)
class _RenderableEntry:
    objects: tuple[Any, ...]
    leading_newline: bool
    kwargs: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _RawEntry:
    text: str


type _ScrollbackEntry = _RenderableEntry | _RawEntry


_OFFSCREEN_CONSOLE_LOCK = threading.Lock()
_OFFSCREEN_CONSOLE_CACHE: dict[int, tuple[Any, io.StringIO, Console]] = {}


def _get_offscreen_console(width: int, palette: Any) -> tuple[io.StringIO, Console]:
    """Return a reusable offscreen Rich Console for `(width, palette)` under `_OFFSCREEN_CONSOLE_LOCK`."""
    cached = _OFFSCREEN_CONSOLE_CACHE.get(width)
    if cached is not None and cached[0] == palette:
        buf, offscreen = cached[1], cached[2]
        buf.seek(0)
        buf.truncate(0)
        return buf, offscreen
    if len(_OFFSCREEN_CONSOLE_CACHE) >= 8:
        _OFFSCREEN_CONSOLE_CACHE.clear()
    buf = io.StringIO()
    offscreen = Console(
        file=buf,
        width=width,
        height=25,
        force_terminal=True,
        color_system="truecolor",
        legacy_windows=False,
        theme=rich_theme(palette),
    )
    _OFFSCREEN_CONSOLE_CACHE[width] = (palette, buf, offscreen)
    return buf, offscreen


def render_to_ansi(*objects: Any, width: int, leading_newline: bool = False, **kwargs: Any) -> str:
    """Render Rich object(s) to an ANSI string at ``width`` columns."""
    w = max(20, width)
    palette = active_palette()
    with _OFFSCREEN_CONSOLE_LOCK:
        buf, offscreen = _get_offscreen_console(w, palette)
        offscreen.print(*objects, **kwargs)
        raw = buf.getvalue()
    if leading_newline:
        raw = "\n" + raw
    return raw


def _clip_cells(text: str, max_cells: int) -> str:
    if max_cells <= 0:
        return ""
    from quartz.tui.native_editor import _grapheme_spans

    out: list[str] = []
    used = 0
    for s_idx, e_idx in _grapheme_spans(text):
        cluster = text[s_idx:e_idx]
        w = cell_len(cluster)
        if used + w > max_cells:
            break
        out.append(cluster)
        used += w
    return "".join(out)


_DIM_STYLE = Style(dim=True)


@functools.lru_cache(maxsize=64)
def _resolve_style(style: str | Style) -> Style:
    return Style.parse(style) if isinstance(style, str) else style


@functools.lru_cache(maxsize=64)
def _sgr_wrap_codes(style: Style) -> tuple[str, str]:
    if not style:
        return "", ""
    rendered = style.render("\x00", color_system=ColorSystem.TRUECOLOR)
    if "\x00" not in rendered:
        return "", ""
    prefix, suffix = rendered.split("\x00", 1)
    return prefix, suffix


def _ansi_span(text: str, style: str | Style | None = None) -> str:
    if not text:
        return ""
    if style is None:
        return text
    resolved = _resolve_style(style) if isinstance(style, str) else style
    prefix, suffix = _sgr_wrap_codes(resolved)
    return f"{prefix}{text}{suffix}" if prefix else text


def _text_to_ansi_lines(renderable: Text, width: int) -> list[str]:
    """Fast direct ANSI conversion for single-line Rich ``Text`` chrome."""
    plain = renderable.plain
    if not plain:
        return []
    if "\n" in plain or "\t" in plain or "\r" in plain:
        return render_rich_lines(renderable, width)
    w = max(1, width)
    plain_w = len(plain) if (plain.isascii() and plain.isprintable()) else cell_len(plain)
    if plain_w > w:
        return render_rich_lines(renderable, width)
    base_style = _resolve_style(renderable.style) if renderable.style else None
    spans = renderable.spans
    if not spans:
        return [_ansi_span(plain, base_style)]
    parts: list[str] = []
    cursor = 0
    for span in spans:
        start = max(0, span.start)
        end = min(len(plain), span.end)
        if end <= start:
            continue
        if start < cursor:
            # Overlapping spans: delegate to Rich for exact style composition.
            return render_rich_lines(renderable, width)
        if start > cursor:
            parts.append(_ansi_span(plain[cursor:start], base_style))
        span_style = _resolve_style(span.style)
        combined = (base_style + span_style) if base_style is not None else span_style
        parts.append(_ansi_span(plain[start:end], combined))
        cursor = end
    if cursor < len(plain):
        parts.append(_ansi_span(plain[cursor:], base_style))
    return ["".join(parts)]


def format_divider_ansi(width: int) -> str:
    """Fast ANSI horizontal rule matching ``format_divider_text(width=width)``."""
    return _ansi_span("─" * max(1, width), _DIM_STYLE)


def format_completion_rows_ansi(completions: list[Any], selected: int | None, width: int) -> list[str]:
    """Render up to 8 completion rows directly to ANSI strings."""
    if not completions:
        return []
    max_rows = min(8, len(completions))
    idx = -1 if selected is None else selected
    if idx < 0:
        start = 0
    else:
        half = max_rows // 2
        start = max(0, min(idx - half, len(completions) - max_rows))
    end = min(len(completions), start + max_rows)
    available = max(1, width)
    sel_style = Style(reverse=True) + active_palette().accent
    out: list[str] = []
    for i in range(start, end):
        comp = completions[i]
        is_sel = i == idx
        label = comp.display or comp.value
        meta = comp.meta
        line = f"  {label}"
        line_w = len(line) if (line.isascii() and line.isprintable()) else cell_len(line)
        if meta:
            room = available - line_w - 2
            if room > 3:
                meta_w = len(meta) if (meta.isascii() and meta.isprintable()) else cell_len(meta)
                trimmed = meta if meta_w <= room else _clip_cells(meta, room - 1) + "…"
                line = f"{line}  {trimmed}"
                line_w = len(line) if (line.isascii() and line.isprintable()) else cell_len(line)
        if line_w > available:
            line = _clip_cells(line, max(0, available - 1)) + "…"
        elif is_sel and line_w < available:
            line = line + " " * (available - line_w)
        out.append(_ansi_span(line, sel_style) if is_sel else line)
    if end < len(completions):
        out.append(_ansi_span(f"   ↓ {len(completions) - end} more", _DIM_STYLE))
    return out


def render_rich_lines(renderable: Any, width: int) -> list[str]:
    """Render a Rich renderable into ANSI lines without trailing newlines."""
    if renderable is None:
        return []
    w = max(1, width)
    palette = active_palette()
    with _OFFSCREEN_CONSOLE_LOCK:
        buf, offscreen = _get_offscreen_console(w, palette)
        offscreen.print(renderable, end="")
        raw = buf.getvalue()
    return raw.split("\n") if raw else []


def format_completion_rows(completions: list[Any], selected: int | None, width: int) -> Text:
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
        label = comp.display or comp.value
        meta = comp.meta
        available = max(1, width)
        line = f"  {label}"
        line_w = cell_len(line)
        if meta:
            room = available - line_w - 2
            if room > 3:
                trimmed = meta if cell_len(meta) <= room else _clip_cells(meta, room - 1) + "…"
                line = f"{line}  {trimmed}"
                line_w = cell_len(line)
        if line_w > available:
            line = _clip_cells(line, max(0, available - 1)) + "…"
        elif is_sel and line_w < available:
            line = line + " " * (available - line_w)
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
    aborting: bool = False,
    queued_count: int = 0,
    submit_mode: str = "steer",
    turn_running: bool = False,
    attachments: int = 0,
) -> Text:
    """Horizontal rule with transient state (abort, queued count, submit mode, attachments)."""
    parts: list[str] = []
    if attachments > 0:
        noun = "attachment" if attachments == 1 else "attachments"
        parts.append(f"{attachments} {noun} (/attach clear)")
    if aborting:
        parts.append("Aborting...")
    elif queued_count > 0:
        parts.append(f"{queued_count} queued")
    if turn_running or submit_mode == "queue":
        parts.append(f"Enter: {submit_mode} (Ctrl+Q)")
    hint = f" {' · '.join(parts)}" if parts else ""
    text = Text()
    if len(hint) >= width:
        text.append(hint[:width], style="dim")
        return text
    text.append("─" * max(1, width - len(hint)), style="dim")
    text.append(hint, style="dim")
    return text


def build_progress_renderable(
    *,
    aborting: bool,
    replaying: bool,
    replay_queued: int,
    live: Any | None,
    status: Any | None,
    jobs: list[dict[str, Any]] | None = None,
) -> Any | None:
    """Build the progress pane renderable for NativeDock."""
    if aborting:
        return Text("Aborting...", style="dim")
    if replaying:
        suffix = f" · {replay_queued} queued" if replay_queued else ""
        return Text(f"Restoring session...{suffix}", style="dim")
    if live is not None:
        return live
    if status is not None:
        return status
    if jobs:
        from rich.console import Group

        from quartz.core.background import job_kind_tag
        from quartz.core.cell_summary import describe_job_label

        rows = [
            Text(
                f"● {job_kind_tag(j.get('kind'))} {describe_job_label(str(j.get('command', '')))} ({j.get('pid', '?')})",
                style="dim",
            )
            for j in jobs[:3]
        ]
        return Group(*rows)
    return None


@dataclass(frozen=True, slots=True)
class CommandOutputWindow:
    """Where the transient command-output pane landed after clamping a scroll offset."""

    total_lines: int
    content_budget: int
    scroll_offset: int

    @property
    def max_offset(self) -> int:
        return max(0, self.total_lines - self.content_budget)

    def scrolled(self, key: str) -> int | None:
        """Compute the next clamped scroll offset for a navigation key, or None if unhandled."""
        page = self.content_budget or 10
        if key in ("up", "ctrl+p"):
            target = self.scroll_offset - 1
        elif key in ("down", "ctrl+n"):
            target = self.scroll_offset + 1
        elif key == "pageup":
            target = self.scroll_offset - page
        elif key == "pagedown":
            target = self.scroll_offset + page
        elif key == "home":
            target = 0
        elif key == "end":
            target = self.max_offset
        else:
            return None
        return min(max(0, target), self.max_offset)


@dataclass(frozen=True, slots=True)
class DockFrameState:
    """Immutable snapshot of dock state passed into ``compose_dock_frame``."""

    width: int
    max_height: int | None
    progress: Any | None
    divider_top: Text
    editor: Any
    banner: Text
    completion_items: tuple[Any, ...] = ()
    completion_selected: int | None = None
    completions: Text | None = None
    bg_jobs: tuple[dict[str, Any], ...] = ()
    command_output: tuple[Any, ...] = ()
    command_output_scroll_offset: int = 0


@dataclass(frozen=True, slots=True)
class DockFrame:
    """Rendered ANSI lines, cursor, and derived layout geometry for one frame."""

    lines: tuple[str, ...]
    cursor: tuple[int, int]
    width: int
    max_height: int | None
    editor_top: int
    editor_rows: int
    command_output_window: CommandOutputWindow | None = None

    @property
    def total_rows(self) -> int:
        return len(self.lines)


_CMD_OUT_CACHE_LOCK = threading.Lock()
_CMD_OUT_CACHE: deque[tuple[tuple[Any, ...], int, Any, list[str]]] = deque(maxlen=4)


def _cached_command_output_lines(items: Sequence[Any], width: int) -> list[str]:
    palette = active_palette()
    items_tuple = items if isinstance(items, tuple) else tuple(items)
    with _CMD_OUT_CACHE_LOCK:
        for cached_items, cached_w, cached_pal, cached_lines in _CMD_OUT_CACHE:
            if (
                cached_w == width
                and cached_pal == palette
                and len(cached_items) == len(items_tuple)
                and all(a is b for a, b in zip(cached_items, items_tuple, strict=True))
            ):
                return cached_lines
    body_lines: list[str] = []
    for item in items_tuple:
        rendered = render_rich_lines(item, width)
        while rendered and not rendered[-1].strip():
            rendered.pop()
        body_lines.extend(rendered)
    with _CMD_OUT_CACHE_LOCK:
        _CMD_OUT_CACHE.append((items_tuple, width, palette, body_lines))
    return body_lines


def render_command_output_window(
    items: Sequence[Any],
    width: int,
    *,
    max_lines: int = 24,
    scroll_offset: int = 0,
) -> tuple[list[str], CommandOutputWindow]:
    """Render the visible window of transient slash-command output below the dock.

    The window is capped to ``max_lines`` (including the footer) so the dock
    frame never exceeds the terminal height; ``scroll_offset`` selects which
    slice is shown and is clamped to the last full window. Returns the ANSI
    lines plus the clamped window so the dock can paginate against real
    totals instead of accumulating an unbounded offset.
    """
    body_lines = _cached_command_output_lines(items, width)

    content_budget = max(1, max_lines - 1)
    total = len(body_lines)
    if not total:
        return [], CommandOutputWindow(total_lines=0, content_budget=content_budget, scroll_offset=0)

    # Reserve the footer's actual line count: at narrow widths the scroll
    # hint wraps to several lines and must not push the frame past max_lines.
    # The footer text depends on the window, so iterate to a fixed point
    # (in practice one extra pass; the cap only guards digit-boundary flips).
    visible: list[str] = []
    footer: list[str] = []
    clamped = 0
    for _ in range(4):
        max_offset = max(0, total - content_budget)
        clamped = min(max(0, scroll_offset), max_offset)
        visible = body_lines[clamped : clamped + content_budget]
        if total > content_budget:
            end = clamped + len(visible)
            footer_text = f"↑/↓ scroll · PgUp/PgDn · lines {clamped + 1}–{end}/{total} · Esc to dismiss"
        else:
            footer_text = "Esc to dismiss"
        footer = render_rich_lines(Text(footer_text, style="dim"), width)
        excess = len(footer) - 1
        if excess <= 0 or content_budget <= 1:
            break
        content_budget = max(1, content_budget - excess)
    window = CommandOutputWindow(total_lines=total, content_budget=content_budget, scroll_offset=clamped)
    return [*visible, *footer], window


def format_command_output_lines(
    items: Sequence[Any],
    width: int,
    *,
    max_lines: int = 24,
    scroll_offset: int = 0,
) -> list[str]:
    """Render transient slash-command output lines below the dock, capped to ``max_lines``."""
    lines, _window = render_command_output_window(items, width, max_lines=max_lines, scroll_offset=scroll_offset)
    return lines


def _format_job_clock(started_at: Any) -> str:
    """Return ``[HH:MM:SS]`` for a job's ``started_at`` epoch timestamp, or ``""``."""
    import datetime

    if isinstance(started_at, bool) or not isinstance(started_at, (int, float)) or started_at <= 0:
        return ""
    return datetime.datetime.fromtimestamp(float(started_at)).astimezone().strftime("[%H:%M:%S]")


def build_bg_jobs_renderable(
    jobs: Sequence[dict[str, Any]],
    width: int,
    *,
    max_rows: int = 5,
) -> Any | None:
    """Render running background jobs/schedules in the dock below the prompt box.

    Layout mirrors the compact task list style:
      ``  ● [12:10:34] cron (every 10 minutes) running``
      ``  ● [12:06:51] rm -rf ~/harbor-jobs/bench-tb2-nohelpers-10 ... running``
    """
    if not jobs:
        return None
    from rich.console import Group

    pal = active_palette()
    ordered = sorted(
        enumerate(jobs),
        key=lambda pair: (float(pair[1].get("started_at") or 0.0), -pair[0]),
        reverse=True,
    )
    visible_jobs = [job for _, job in ordered[: max(1, max_rows)]]
    rows: list[Text] = []
    safe_width = max(1, int(width))

    for job in visible_jobs:
        clock = _format_job_clock(job.get("started_at"))
        prefix_lead = "  ● "
        clock_part = f"{clock} " if clock else ""
        status_part = " running"

        if job.get("kind") == "cron":
            desc = str(job.get("description") or job.get("schedule") or "scheduled")
            body = f"cron ({desc})"
        else:
            raw_cmd = " ".join(str(job.get("command") or "").split())
            body = raw_cmd or f"pid {job.get('pid', '?')}"

        fixed_cells = cell_len(prefix_lead) + cell_len(clock_part) + cell_len(status_part)
        if clock_part and fixed_cells + 8 > safe_width:
            clock_part = ""
            fixed_cells = cell_len(prefix_lead) + cell_len(status_part)
        body_budget = max(0, safe_width - fixed_cells)
        if cell_len(body) > body_budget:
            if body_budget > 4:
                body = _clip_cells(body, body_budget - 4).rstrip() + " ..."
            else:
                body = _clip_cells(body, body_budget)

        row = Text()
        row.append(prefix_lead, style=pal.warning)
        if clock_part:
            row.append(clock_part, style="dim")
        if body:
            row.append(body)
        row.append(status_part, style=pal.warning)
        rows.append(row)

    overflow = len(jobs) - len(visible_jobs)
    if overflow > 0:
        more_text = f"  +{overflow} more · /jobs"
        if cell_len(more_text) > safe_width:
            more_text = _clip_cells(more_text, safe_width)
        rows.append(Text(more_text, style="dim"))
    return Group(*rows)


def compose_dock_frame(state: DockFrameState) -> DockFrame:
    """Purely compose a ``DockFrame`` (lines, cursor, and derived layout) from ``state``."""
    width = state.width
    lines: list[str] = []
    if state.progress is not None:
        lines.extend(render_rich_lines(state.progress, width))
    lines.extend(_text_to_ansi_lines(state.divider_top, width))

    prompt_prefix = "❯ "
    pal = active_palette()
    accent_prefix = _ansi_span(prompt_prefix, pal.accent)
    render_plain = getattr(state.editor, "render_plain", None)
    editor_top = len(lines)
    if callable(render_plain):
        plain_rows, ed_cursor, is_placeholder = render_plain(max(1, width - len(prompt_prefix)), max_height=8)
        for idx, row_str in enumerate(plain_rows):
            prefix = accent_prefix if idx == 0 else "  "
            body = _ansi_span(row_str, _DIM_STYLE) if is_placeholder else row_str
            lines.append(f"{prefix}{body}")
    else:
        ed = state.editor.render(max(1, width - len(prompt_prefix)), max_height=8)
        ed_cursor = ed.cursor
        for idx, row_text in enumerate(ed.lines):
            prefix = accent_prefix if idx == 0 else "  "
            row_lines = _text_to_ansi_lines(row_text, max(1, width - len(prompt_prefix)))
            lines.append(f"{prefix}{row_lines[0]}" if row_lines else prefix)
    editor_rows = len(lines) - editor_top
    cursor = (editor_top + ed_cursor[0], len(prompt_prefix) + ed_cursor[1])

    if state.completions is not None:
        lines.extend(render_rich_lines(state.completions, width))
    elif state.completion_items:
        lines.extend(format_completion_rows_ansi(list(state.completion_items), state.completion_selected, width))
    divider_ansi = format_divider_ansi(width)
    lines.append(divider_ansi)
    if state.bg_jobs:
        bg_renderable = build_bg_jobs_renderable(state.bg_jobs, width)
        if bg_renderable is not None:
            lines.extend(render_rich_lines(bg_renderable, width))
            lines.append(divider_ansi)
    lines.extend(_text_to_ansi_lines(state.banner, width))

    window: CommandOutputWindow | None = None
    if state.command_output:
        available = max(3, state.max_height - len(lines) - 2) if state.max_height is not None else 24
        cmd_lines, window = render_command_output_window(
            state.command_output,
            width,
            max_lines=available,
            scroll_offset=state.command_output_scroll_offset,
        )
        if cmd_lines:
            lines.append("")
            lines.extend(cmd_lines)
    return DockFrame(
        lines=tuple(lines),
        cursor=cursor,
        width=width,
        max_height=state.max_height,
        editor_top=editor_top,
        editor_rows=editor_rows,
        command_output_window=window,
    )


def render_dock_frame(
    *,
    width: int,
    progress: Any | None,
    divider_top: Text,
    editor: Any,
    completions: Text | None,
    banner: Text,
    bg_jobs: Sequence[dict[str, Any]] | None = None,
    command_output: Sequence[Any] | None = None,
    max_height: int | None = None,
    command_output_scroll_offset: int = 0,
    command_output_window: list[CommandOutputWindow] | None = None,
) -> tuple[list[str], tuple[int, int]]:
    """Render the inline dock frame and return ``(ansi_lines, cursor)``."""
    frame = compose_dock_frame(
        DockFrameState(
            width=width,
            max_height=max_height,
            progress=progress,
            divider_top=divider_top,
            editor=editor,
            banner=banner,
            completions=completions,
            bg_jobs=tuple(bg_jobs) if bg_jobs else (),
            command_output=tuple(command_output) if command_output else (),
            command_output_scroll_offset=command_output_scroll_offset,
        )
    )
    if command_output_window is not None and frame.command_output_window is not None:
        command_output_window.append(frame.command_output_window)
    return list(frame.lines), frame.cursor


@dataclass(frozen=True, slots=True)
class _PaintedFrame:
    """Immutable snapshot of the currently painted inline region and viewport dimensions."""

    lines: tuple[str, ...] = ()
    viewport_width: int | None = None
    viewport_height: int | None = None

    @property
    def row_count(self) -> int:
        return len(self.lines)


class InlineRenderer:
    """Owns the bottom inline terminal region and real scrollback emission above it."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._lock = threading.Lock()
        self._frame = _PaintedFrame()
        self._cursor_row = 0
        self._cursor_col = 0
        self._cursor_visible = True
        self._scrollback_width: int | None = None
        self._history: deque[_ScrollbackEntry] = deque(maxlen=_MAX_SCROLLBACK_ENTRIES)
        self._pending_scrollback: list[str] = []

    @property
    def painted_height(self) -> int:
        return self._frame.row_count

    @property
    def painted_width(self) -> int | None:
        return self._frame.viewport_width

    @property
    def viewport_height(self) -> int | None:
        return self._frame.viewport_height

    @property
    def cursor_row(self) -> int:
        return self._cursor_row

    def queue_renderable(self, *objects: Any, width: int, leading_newline: bool = False, **kwargs: Any) -> None:
        text = render_to_ansi(*objects, width=width, leading_newline=leading_newline, **kwargs)
        entry = _RenderableEntry(objects=objects, leading_newline=leading_newline, kwargs=dict(kwargs))
        with self._lock:
            self._history.append(entry)
            self._pending_scrollback.append(text)

    def queue_raw(self, text: str) -> None:
        if not text:
            return
        normalized = text if text.endswith("\n") else text + "\n"
        with self._lock:
            self._history.append(_RawEntry(text=normalized))
            self._pending_scrollback.append(normalized)

    def _move_to_region_top(self) -> str:
        seq = "\r"
        if self._cursor_row > 0:
            seq += f"\x1b[{self._cursor_row}A"
        return seq

    def paint(
        self,
        lines: list[str],
        cursor: tuple[int, int] | None,
        *,
        width: int,
        height: int | None = None,
        force: bool = False,
    ) -> None:
        """Flush any queued scrollback above the region, then paint ``lines``."""
        with self._lock:
            pending = "".join(self._pending_scrollback)
            self._pending_scrollback.clear()

        new_lines = tuple(lines)
        if height is not None:
            max_rows = max(1, height)
            if len(new_lines) > max_rows:
                if cursor is not None:
                    c_row = max(0, min(cursor[0], len(new_lines) - 1))
                    start = max(0, min(c_row - max_rows + 1, len(new_lines) - max_rows))
                    cursor = (c_row - start, cursor[1])
                else:
                    start = len(new_lines) - max_rows
                new_lines = new_lines[start : start + max_rows]
        prev = self._frame
        next_vh = height if height is not None else prev.viewport_height
        height_changed = height is not None and prev.viewport_height is not None and prev.viewport_height != height

        if (
            not pending
            and not force
            and not height_changed
            and new_lines == prev.lines
            and prev.viewport_width == width
        ):
            if height is not None and prev.viewport_height != height:
                self._frame = _PaintedFrame(
                    lines=prev.lines, viewport_width=prev.viewport_width, viewport_height=height
                )
            # Only move cursor if needed
            self._park_cursor(cursor)
            return

        out: list[str] = [_SYNC_BEGIN, _HIDE_CURSOR]

        if pending:
            if prev.lines:
                out.append(self._move_to_region_top())
                out.append("\x1b[J")
            out.append(pending)
            if not pending.endswith("\n"):
                out.append("\n")
            prev = _PaintedFrame(lines=(), viewport_width=prev.viewport_width, viewport_height=prev.viewport_height)
            self._frame = prev
            self._cursor_row = 0

        if prev.lines:
            out.append(self._move_to_region_top())

        prev_len = prev.row_count
        new_len = len(new_lines)
        full_redraw = force or height_changed or not prev.lines or prev.viewport_width != width or new_len != prev_len

        if full_redraw:
            for idx, line in enumerate(new_lines):
                if idx > 0:
                    out.append("\r\n")
                out.append("\r\x1b[2K")
                out.append(line)
            out.append("\x1b[J")
            final_row = max(0, new_len - 1)
        else:
            # Same height and width: line-diff only changed rows
            cur = 0
            for idx, (old, new) in enumerate(zip(prev.lines, new_lines, strict=True)):
                if old == new:
                    continue
                if idx > cur:
                    out.append(f"\x1b[{idx - cur}B")
                out.append("\r\x1b[2K")
                out.append(new)
                cur = idx
            final_row = cur

        self._frame = _PaintedFrame(lines=new_lines, viewport_width=width, viewport_height=next_vh)
        if self._scrollback_width is None:
            self._scrollback_width = width
        self._cursor_row = final_row

        out.extend(self._cursor_move_seq(cursor, new_len))
        out.append(_SYNC_END)
        self._write("".join(out))

    def _cursor_move_seq(self, cursor: tuple[int, int] | None, total_rows: int) -> list[str]:
        if cursor is None or total_rows <= 0:
            self._cursor_visible = False
            return [_HIDE_CURSOR]
        target_row = max(0, min(cursor[0], total_rows - 1))
        target_col = max(0, cursor[1])
        parts: list[str] = []
        delta = target_row - self._cursor_row
        if delta < 0:
            parts.append(f"\x1b[{-delta}A")
        elif delta > 0:
            parts.append(f"\x1b[{delta}B")
        parts.append(f"\r\x1b[{target_col}C" if target_col > 0 else "\r")
        parts.append(_SHOW_CURSOR)
        self._cursor_row = target_row
        self._cursor_col = target_col
        self._cursor_visible = True
        return parts

    def _park_cursor(self, cursor: tuple[int, int] | None) -> None:
        if cursor is None and not self._cursor_visible:
            return
        if cursor is not None and self._cursor_visible and self._frame.row_count > 0:
            target_row = max(0, min(cursor[0], self._frame.row_count - 1))
            target_col = max(0, cursor[1])
            if target_row == self._cursor_row and target_col == self._cursor_col:
                return
        seq = self._cursor_move_seq(cursor, self._frame.row_count)
        if seq:
            self._write("".join(seq))

    def rebuild_scrollback(self, columns: int, *, force: bool = False) -> bool:
        """Clear viewport+scrollback and re-render buffered entries at ``columns``."""
        if columns <= 0:
            return False
        if not force and (self._scrollback_width is None or self._scrollback_width == columns):
            return False
        with self._lock:
            entries = list(self._history)
            self._pending_scrollback.clear()

        render_width = max(20, columns)
        chunks: list[str] = []
        for entry in entries:
            if isinstance(entry, _RenderableEntry):
                chunks.append(
                    render_to_ansi(
                        *entry.objects,
                        width=render_width,
                        leading_newline=entry.leading_newline,
                        **entry.kwargs,
                    )
                )
            else:
                chunks.append(entry.text)
        body = "".join(chunks)
        if body and not body.endswith("\n"):
            body += "\n"
        self._write("\x1b[3J\x1b[2J\x1b[H" + body)
        self._frame = _PaintedFrame(lines=(), viewport_width=columns, viewport_height=self._frame.viewport_height)
        self._cursor_row = 0
        self._cursor_col = 0
        self._scrollback_width = columns
        return True

    def clear_region(self) -> None:
        """Erase only the inline dock region on exit, preserving scrollback above."""
        seq = [_SHOW_CURSOR]
        if self._frame.lines:
            seq.append(self._move_to_region_top())
            seq.append("\x1b[J")
        self._frame = _PaintedFrame(
            lines=(),
            viewport_width=self._frame.viewport_width,
            viewport_height=self._frame.viewport_height,
        )
        self._cursor_row = 0
        self._cursor_col = 0
        self._cursor_visible = True
        self._write("".join(seq))

    def _write(self, data: str) -> None:
        if not data:
            return
        with contextlib.suppress(OSError, ValueError), TERMINAL_WRITE_LOCK:
            self._stream.write(data)
            self._stream.flush()
