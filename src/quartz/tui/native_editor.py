"""Lightweight multi-line and single-line text buffer with soft wrapping."""

from __future__ import annotations

import functools
import unicodedata
from dataclasses import dataclass

from rich.cells import cell_len
from rich.text import Text

from quartz.tui.native_keys import InputEvent, PasteEvent

_TAB_WIDTH = 4


def _is_cluster_extender(ch: str) -> bool:
    cp = ord(ch)
    if 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF or 0x1F3FB <= cp <= 0x1F3FF:
        return True
    return unicodedata.category(ch) in ("Mn", "Mc", "Me")


def _grapheme_spans(line: str) -> list[tuple[int, int]]:
    """Split *line* into approximate grapheme-cluster index ranges ``(start, end)``."""
    if not line:
        return []
    spans: list[tuple[int, int]] = []
    n = len(line)
    start = 0
    i = 1
    while i < n:
        ch = line[i]
        prev = line[i - 1]
        if prev == "\u200d" or ch == "\u200d" or _is_cluster_extender(ch):
            i += 1
            continue
        spans.append((start, i))
        start = i
        i += 1
    spans.append((start, n))
    return spans


def _expand_display_cluster(cluster: str, col_offset: int) -> str:
    if cluster == "\t":
        return " " * (_TAB_WIDTH - (col_offset % _TAB_WIDTH))
    return cluster


@functools.lru_cache(maxsize=512)
def _wrap_line(line: str, width: int) -> tuple[tuple[int, int, str], ...]:
    """Wrap one logical line into visual segments ``(start_col, end_col, display_text)``."""
    width = max(1, width)
    if not line:
        return ((0, 0, ""),)
    if line.isascii() and line.isprintable():
        n = len(line)
        if n <= width:
            return ((0, n, line),)
        return tuple((i, min(i + width, n), line[i : i + width]) for i in range(0, n, width))
    segments: list[tuple[int, int, str]] = []
    seg_start = 0
    seg_parts: list[str] = []
    col_w = 0
    for s_idx, e_idx in _grapheme_spans(line):
        disp = _expand_display_cluster(line[s_idx:e_idx], col_w)
        w = max(0, cell_len(disp))
        if col_w > 0 and col_w + w > width:
            segments.append((seg_start, s_idx, "".join(seg_parts)))
            seg_start = s_idx
            disp = _expand_display_cluster(line[s_idx:e_idx], 0)
            w = max(0, cell_len(disp))
            seg_parts = [disp]
            col_w = w
        else:
            seg_parts.append(disp)
            col_w += w
    segments.append((seg_start, len(line), "".join(seg_parts)))
    return tuple(segments)


def _display_width_slice(line: str, start: int, end: int, initial_col: int = 0) -> int:
    """Display cell width of ``line[start:end]`` with tabs expanded and ZWJ clusters intact."""
    sub = line[start:end]
    if not sub:
        return 0
    if sub.isascii() and sub.isprintable():
        return len(sub)
    col = initial_col
    for s_idx, e_idx in _grapheme_spans(sub):
        disp = _expand_display_cluster(sub[s_idx:e_idx], col)
        col += max(0, cell_len(disp))
    return col - initial_col


class _DocumentAdapter:
    """Thin Textual-compatible document adapter for DockInputFlowMixin."""

    def __init__(self, buf: TextBuffer) -> None:
        self._buf = buf

    @property
    def line_count(self) -> int:
        return len(self._buf._lines)

    @property
    def end(self) -> tuple[int, int]:
        last = len(self._buf._lines) - 1
        return (last, len(self._buf._lines[last]))

    def get_line(self, row: int) -> str:
        if 0 <= row < len(self._buf._lines):
            return self._buf._lines[row]
        return ""

    def get_location_from_index(self, index: int) -> tuple[int, int]:
        rem = max(0, index)
        for row, line in enumerate(self._buf._lines):
            if rem <= len(line):
                return (row, rem)
            rem -= len(line) + 1
        return self.end


@dataclass(slots=True)
class RenderedEditor:
    """Visual lines and cursor position (row, col) relative to the editor top-left."""

    lines: list[Text]
    cursor: tuple[int, int]


class TextBuffer:
    """Editable text buffer supporting multi-line soft-wrap and single-line password modes."""

    def __init__(
        self,
        initial: str = "",
        *,
        multiline: bool = True,
        password: bool = False,
        placeholder: str = "",
    ) -> None:
        self._multiline = multiline
        self._password = password
        self._placeholder = placeholder
        self._lines: list[str] = [""]
        self._row = 0
        self._col = 0
        self._scroll_top = 0
        # Delta undo entries: (start_row, end_row, old_slice, cursor_row, cursor_col)
        self._undo_stack: list[tuple[int, int, tuple[str, ...], int, int]] = []
        self._last_undo_end: tuple[str, int, int] | None = None
        self.document = _DocumentAdapter(self)
        if initial:
            self.load_text(initial)

    def _push_undo_range(
        self,
        start_row: int,
        end_row: int,
        old_slice: tuple[str, ...],
        *,
        coalesce: tuple[str, int, int] | None = None,
        next_end: tuple[str, int, int] | None = None,
    ) -> None:
        if coalesce is not None and self._undo_stack and self._last_undo_end == coalesce:
            self._last_undo_end = next_end
            return
        self._undo_stack.append((start_row, end_row, old_slice, self._row, self._col))
        if len(self._undo_stack) > 50:
            del self._undo_stack[:-50]
        self._last_undo_end = next_end

    def _push_undo(self) -> None:
        self._push_undo_range(0, len(self._lines), tuple(self._lines))

    def undo(self) -> bool:
        """Restore the previous text snapshot (Ctrl+Z)."""
        self._last_undo_end = None
        if not self._undo_stack:
            return False
        start_row, end_row, old_slice, row, col = self._undo_stack.pop()
        self._lines[start_row:end_row] = old_slice
        if not self._lines:
            self._lines = [""]
        self._row = min(row, len(self._lines) - 1)
        self._col = min(col, len(self._lines[self._row]))
        return True

    def text_before_cursor(self) -> str:
        """Return text before the cursor without joining and re-splitting the buffer."""
        if self._row <= 0:
            return self._lines[0][: self._col] if self._lines else ""
        parts = self._lines[: self._row]
        parts.append(self._lines[self._row][: self._col])
        return "\n".join(parts)

    @property
    def text(self) -> str:
        return "\n".join(self._lines)

    @property
    def value(self) -> str:
        return self.text

    @value.setter
    def value(self, text: str) -> None:
        self.load_text(text)

    @property
    def cursor_location(self) -> tuple[int, int]:
        return (self._row, self._col)

    def clear(self) -> None:
        if any(self._lines):
            self._push_undo_range(0, 1, tuple(self._lines))
        self._last_undo_end = None
        self._lines = [""]
        self._row = 0
        self._col = 0
        self._scroll_top = 0

    def load_text(self, text: str) -> None:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if not self._multiline:
            normalized = normalized.replace("\n", " ")
        self._lines = normalized.split("\n")
        self._row = len(self._lines) - 1
        self._col = len(self._lines[self._row])
        self._scroll_top = 0
        self._last_undo_end = None

    def move_cursor(self, location: tuple[int, int]) -> None:
        row = max(0, min(location[0], len(self._lines) - 1))
        col = max(0, min(location[1], len(self._lines[row])))
        if row != self._row or col != self._col:
            self._last_undo_end = None
        self._row = row
        self._col = col

    def insert(self, text: str) -> None:
        if not text:
            return
        cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
        if not self._multiline:
            cleaned = cleaned.replace("\n", " ")
        line = self._lines[self._row]
        before = line[: self._col]
        after = line[self._col :]
        parts = cleaned.split("\n")
        if len(parts) == 1:
            part = parts[0]
            if len(part) == 1:
                self._push_undo_range(
                    self._row,
                    self._row + 1,
                    (line,),
                    coalesce=("insert", self._row, self._col),
                    next_end=("insert", self._row, self._col + 1),
                )
            else:
                self._push_undo_range(self._row, self._row + 1, (line,))
            self._lines[self._row] = before + part + after
            self._col += len(part)
            return
        new_lines = [before + parts[0], *parts[1:-1], parts[-1] + after]
        self._push_undo_range(self._row, self._row + len(new_lines), (line,))
        self._lines[self._row : self._row + 1] = new_lines
        self._row += len(parts) - 1
        self._col = len(parts[-1])

    def replace(self, insert: str, start: tuple[int, int], end: tuple[int, int]) -> None:
        s_row, s_col = max(0, min(start[0], len(self._lines) - 1)), max(0, start[1])
        e_row, e_col = max(0, min(end[0], len(self._lines) - 1)), max(0, end[1])
        if (s_row, s_col) > (e_row, e_col):
            s_row, s_col, e_row, e_col = e_row, e_col, s_row, s_col
        old_slice = tuple(self._lines[s_row : e_row + 1])
        prefix = self._lines[s_row][:s_col]
        suffix = self._lines[e_row][e_col:]
        cleaned = insert.replace("\r\n", "\n").replace("\r", "\n")
        if not self._multiline:
            cleaned = cleaned.replace("\n", " ")
        parts = cleaned.split("\n")
        if len(parts) == 1:
            new_lines = [prefix + parts[0] + suffix]
            new_row = s_row
            new_col = len(prefix) + len(parts[0])
        else:
            new_lines = [prefix + parts[0], *parts[1:-1], parts[-1] + suffix]
            new_row = s_row + len(parts) - 1
            new_col = len(parts[-1])
        self._push_undo_range(s_row, s_row + len(new_lines), old_slice)
        self._lines[s_row : e_row + 1] = new_lines
        self._row = new_row
        self._col = new_col

    # -- editing actions --------------------------------------------------

    def backspace(self) -> bool:
        if self._col > 0:
            line = self._lines[self._row]
            self._push_undo_range(
                self._row,
                self._row + 1,
                (line,),
                coalesce=("backspace", self._row, self._col),
                next_end=("backspace", self._row, self._col - 1),
            )
            self._lines[self._row] = line[: self._col - 1] + line[self._col :]
            self._col -= 1
            return True
        if self._row > 0:
            prev = self._lines[self._row - 1]
            cur = self._lines[self._row]
            self._push_undo_range(self._row - 1, self._row, (prev, cur))
            self._lines.pop(self._row)
            self._row -= 1
            self._col = len(prev)
            self._lines[self._row] = prev + cur
            return True
        return False

    def delete_forward(self) -> bool:
        line = self._lines[self._row]
        if self._col < len(line):
            self._push_undo_range(self._row, self._row + 1, (line,))
            self._lines[self._row] = line[: self._col] + line[self._col + 1 :]
            return True
        if self._row + 1 < len(self._lines):
            nxt = self._lines[self._row + 1]
            self._push_undo_range(self._row, self._row + 1, (line, nxt))
            self._lines.pop(self._row + 1)
            self._lines[self._row] = line + nxt
            return True
        return False

    def delete_word_backward(self) -> bool:
        line = self._lines[self._row]
        if self._col == 0:
            return self.backspace()
        self._push_undo_range(self._row, self._row + 1, (line,))
        i = self._col
        while i > 0 and line[i - 1].isspace():
            i -= 1
        while i > 0 and not line[i - 1].isspace():
            i -= 1
        self._lines[self._row] = line[:i] + line[self._col :]
        self._col = i
        return True

    def kill_to_end(self) -> bool:
        line = self._lines[self._row]
        if self._col < len(line):
            self._push_undo_range(self._row, self._row + 1, (line,))
            self._lines[self._row] = line[: self._col]
            return True
        return self.delete_forward()

    def kill_to_start(self) -> bool:
        if self._col == 0:
            return False
        line = self._lines[self._row]
        self._push_undo_range(self._row, self._row + 1, (line,))
        self._lines[self._row] = line[self._col :]
        self._col = 0
        return True

    def move_left(self) -> None:
        if self._col > 0:
            self._col -= 1
        elif self._row > 0:
            self._row -= 1
            self._col = len(self._lines[self._row])

    def move_right(self) -> None:
        if self._col < len(self._lines[self._row]):
            self._col += 1
        elif self._row + 1 < len(self._lines):
            self._row += 1
            self._col = 0

    def move_word_left(self) -> None:
        line = self._lines[self._row]
        if self._col == 0:
            self.move_left()
            return
        i = self._col
        while i > 0 and line[i - 1].isspace():
            i -= 1
        while i > 0 and not line[i - 1].isspace():
            i -= 1
        self._col = i

    def move_word_right(self) -> None:
        line = self._lines[self._row]
        if self._col >= len(line):
            self.move_right()
            return
        i = self._col
        while i < len(line) and not line[i].isspace():
            i += 1
        while i < len(line) and line[i].isspace():
            i += 1
        self._col = i

    def move_up(self) -> bool:
        if self._row > 0:
            self._row -= 1
            self._col = min(self._col, len(self._lines[self._row]))
            return True
        return False

    def move_down(self) -> bool:
        if self._row + 1 < len(self._lines):
            self._row += 1
            self._col = min(self._col, len(self._lines[self._row]))
            return True
        return False

    def _visual_segment_index(self, width: int) -> tuple[tuple[tuple[int, int, str], ...], int, int]:
        line = self._lines[self._row]
        segs = _wrap_line(line, max(1, width))
        for seg_idx, (s_col, e_col, _seg_text) in enumerate(segs):
            is_last = seg_idx == len(segs) - 1
            if s_col <= self._col < e_col or (is_last and self._col == e_col):
                return segs, seg_idx, self._col - s_col
        return segs, len(segs) - 1, 0

    def move_up_visual(self, width: int) -> bool:
        """Move up by one visual wrapped row; returns False only at visual row 0."""
        segs, seg_idx, offset = self._visual_segment_index(width)
        if seg_idx > 0:
            prev_start, prev_end, _ = segs[seg_idx - 1]
            self._col = min(prev_start + offset, max(prev_start, prev_end - 1))
            return True
        if self._row > 0:
            self._row -= 1
            prev_segs = _wrap_line(self._lines[self._row], max(1, width))
            last_start, last_end, _ = prev_segs[-1]
            self._col = min(last_start + offset, last_end)
            return True
        return False

    def move_down_visual(self, width: int) -> bool:
        """Move down by one visual wrapped row; returns False only on the final visual row."""
        segs, seg_idx, offset = self._visual_segment_index(width)
        if seg_idx + 1 < len(segs):
            nxt_start, nxt_end, _ = segs[seg_idx + 1]
            self._col = min(nxt_start + offset, nxt_end)
            return True
        if self._row + 1 < len(self._lines):
            self._row += 1
            nxt_segs = _wrap_line(self._lines[self._row], max(1, width))
            first_start, first_end, _ = nxt_segs[0]
            self._col = min(first_start + offset, first_end)
            return True
        return False

    def handle_edit_event(self, event: InputEvent) -> bool:
        """Apply standard editing/navigation keys; return True if consumed."""
        if isinstance(event, PasteEvent):
            self.insert(event.text)
            return True
        key = event.key
        if event.text:
            self.insert(event.text)
            return True
        actions = {
            "ctrl+z": self.undo,
            "backspace": self.backspace,
            "delete": self.delete_forward,
            "ctrl+w": self.delete_word_backward,
            "alt+backspace": self.delete_word_backward,
            "ctrl+k": self.kill_to_end,
            "ctrl+u": self.kill_to_start,
            "left": self.move_left,
            "right": self.move_right,
            "ctrl+b": self.move_left,
            "ctrl+f": self.move_right,
            "ctrl+left": self.move_word_left,
            "alt+left": self.move_word_left,
            "alt+b": self.move_word_left,
            "ctrl+right": self.move_word_right,
            "alt+right": self.move_word_right,
            "alt+f": self.move_word_right,
            "home": lambda: self.move_cursor((self._row, 0)),
            "ctrl+a": lambda: self.move_cursor((self._row, 0)),
            "end": lambda: self.move_cursor((self._row, len(self._lines[self._row]))),
            "ctrl+e": lambda: self.move_cursor((self._row, len(self._lines[self._row]))),
        }
        fn = actions.get(key)
        if fn is None:
            return False
        fn()
        return True

    # -- rendering --------------------------------------------------------

    def render_plain(self, width: int, *, max_height: int = 8) -> tuple[list[str], tuple[int, int], bool]:
        """Render visible rows as plain strings: ``(lines, cursor, is_placeholder)``."""
        width = max(1, width)
        if not self._multiline:
            return self._render_single_line_plain(width)
        if len(self._lines) == 1 and not self._lines[0] and self._placeholder:
            return ([self._placeholder[:width]], (0, 0), True)
        visual_rows: list[str] = []
        cursor_vrow = 0
        cursor_vcol = 0
        for row_idx, line in enumerate(self._lines):
            display_line = "•" * len(line) if self._password else line
            if len(display_line) <= width and (
                not display_line or (display_line.isascii() and display_line.isprintable())
            ):
                vrow = len(visual_rows)
                visual_rows.append(display_line)
                if row_idx == self._row:
                    cursor_vrow = vrow
                    cursor_vcol = self._col if self._col < width else max(0, width - 1)
                continue
            segs = _wrap_line(display_line, width)
            for seg_idx, (s_col, e_col, seg_text) in enumerate(segs):
                vrow = len(visual_rows)
                visual_rows.append(seg_text)
                if row_idx == self._row:
                    is_last_seg = seg_idx == len(segs) - 1
                    if s_col <= self._col < e_col or (is_last_seg and self._col == e_col):
                        cursor_vrow = vrow
                        cursor_vcol = _display_width_slice(display_line, s_col, self._col)
                        if cursor_vcol >= width:
                            cursor_vcol = max(0, width - 1)
        if not visual_rows:
            visual_rows = [""]

        if len(visual_rows) > max_height:
            if cursor_vrow < self._scroll_top:
                self._scroll_top = cursor_vrow
            elif cursor_vrow >= self._scroll_top + max_height:
                self._scroll_top = cursor_vrow - max_height + 1
            self._scroll_top = max(0, min(self._scroll_top, len(visual_rows) - max_height))
            visible = visual_rows[self._scroll_top : self._scroll_top + max_height]
            cursor_vrow -= self._scroll_top
        else:
            self._scroll_top = 0
            visible = visual_rows

        return (visible, (cursor_vrow, cursor_vcol), False)

    def render(self, width: int, *, max_height: int = 8) -> RenderedEditor:
        """Render the buffer soft-wrapped to ``width`` columns, capped at ``max_height``."""
        visible, cursor, is_placeholder = self.render_plain(width, max_height=max_height)
        if is_placeholder:
            return RenderedEditor([Text(visible[0], style="dim")], cursor)
        return RenderedEditor([Text(row) for row in visible], cursor)

    def _render_single_line_plain(self, width: int) -> tuple[list[str], tuple[int, int], bool]:
        raw = self._lines[0] if self._lines else ""
        if not raw and self._placeholder:
            return ([self._placeholder[:width]], (0, 0), True)
        display = "•" * len(raw) if self._password else raw
        if display.isascii() and display.isprintable():
            if len(display) < width:
                return ([display], (0, self._col), False)
            start = max(0, self._col - width + 1)
            return ([display[start : start + width]], (0, min(width - 1, self._col - start)), False)
        spans = _grapheme_spans(display)
        clusters: list[tuple[int, int, str, int]] = []
        total_w = 0
        cursor_x = 0
        for s_idx, e_idx in spans:
            disp = _expand_display_cluster(display[s_idx:e_idx], total_w)
            w = max(0, cell_len(disp))
            if s_idx < self._col:
                cursor_x += w
            clusters.append((s_idx, e_idx, disp, w))
            total_w += w
        if total_w < width:
            return (["".join(c[2] for c in clusters)], (0, cursor_x), False)
        # Horizontal window keeping cursor visible on cluster boundaries.
        start_c = 0
        vis_cursor_x = cursor_x
        while start_c < len(clusters) and clusters[start_c][0] < self._col and vis_cursor_x >= width:
            vis_cursor_x -= clusters[start_c][3]
            start_c += 1
        out: list[str] = []
        used = 0
        for _, _, disp, w in clusters[start_c:]:
            if used + w > width:
                break
            out.append(disp)
            used += w
        return (["".join(out)], (0, min(width - 1, vis_cursor_x)), False)
