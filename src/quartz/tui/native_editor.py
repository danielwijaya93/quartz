"""Lightweight multi-line and single-line text buffer with soft wrapping."""

from __future__ import annotations

from dataclasses import dataclass

from rich.cells import cell_len
from rich.text import Text

from quartz.tui.native_keys import InputEvent, PasteEvent


def _wrap_line(line: str, width: int) -> list[tuple[int, int, str]]:
    """Wrap one logical line into visual segments ``(start_col, end_col, text)``."""
    width = max(1, width)
    if not line:
        return [(0, 0, "")]
    segments: list[tuple[int, int, str]] = []
    start = 0
    col_w = 0
    for idx, ch in enumerate(line):
        w = max(0, cell_len(ch))
        if col_w > 0 and col_w + w > width:
            segments.append((start, idx, line[start:idx]))
            start = idx
            col_w = w
        else:
            col_w += w
    segments.append((start, len(line), line[start:]))
    return segments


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
        self.document = _DocumentAdapter(self)
        if initial:
            self.load_text(initial)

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

    def move_cursor(self, location: tuple[int, int]) -> None:
        row = max(0, min(location[0], len(self._lines) - 1))
        col = max(0, min(location[1], len(self._lines[row])))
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
            self._lines[self._row] = before + parts[0] + after
            self._col += len(parts[0])
            return
        new_lines = [before + parts[0], *parts[1:-1], parts[-1] + after]
        self._lines[self._row : self._row + 1] = new_lines
        self._row += len(parts) - 1
        self._col = len(parts[-1])

    def replace(self, insert: str, start: tuple[int, int], end: tuple[int, int]) -> None:
        s_row, s_col = max(0, min(start[0], len(self._lines) - 1)), max(0, start[1])
        e_row, e_col = max(0, min(end[0], len(self._lines) - 1)), max(0, end[1])
        if (s_row, s_col) > (e_row, e_col):
            s_row, s_col, e_row, e_col = e_row, e_col, s_row, s_col
        prefix = self._lines[s_row][:s_col]
        suffix = self._lines[e_row][e_col:]
        self._lines[s_row : e_row + 1] = [prefix + suffix]
        self._row = s_row
        self._col = len(prefix)
        self.insert(insert)

    # -- editing actions --------------------------------------------------

    def backspace(self) -> bool:
        if self._col > 0:
            line = self._lines[self._row]
            self._lines[self._row] = line[: self._col - 1] + line[self._col :]
            self._col -= 1
            return True
        if self._row > 0:
            prev = self._lines[self._row - 1]
            cur = self._lines.pop(self._row)
            self._row -= 1
            self._col = len(prev)
            self._lines[self._row] = prev + cur
            return True
        return False

    def delete_forward(self) -> bool:
        line = self._lines[self._row]
        if self._col < len(line):
            self._lines[self._row] = line[: self._col] + line[self._col + 1 :]
            return True
        if self._row + 1 < len(self._lines):
            nxt = self._lines.pop(self._row + 1)
            self._lines[self._row] = line + nxt
            return True
        return False

    def delete_word_backward(self) -> bool:
        line = self._lines[self._row]
        if self._col == 0:
            return self.backspace()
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
            self._lines[self._row] = line[: self._col]
            return True
        return self.delete_forward()

    def kill_to_start(self) -> bool:
        if self._col == 0:
            return False
        line = self._lines[self._row]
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

    def render(self, width: int, *, max_height: int = 8) -> RenderedEditor:
        """Render the buffer soft-wrapped to ``width`` columns, capped at ``max_height``."""
        width = max(1, width)
        if not self._multiline:
            return self._render_single_line(width)
        visual_rows: list[str] = []
        cursor_vrow = 0
        cursor_vcol = 0
        for row_idx, line in enumerate(self._lines):
            display_line = "•" * len(line) if self._password else line
            segs = _wrap_line(display_line, width)
            for seg_idx, (s_col, e_col, seg_text) in enumerate(segs):
                vrow = len(visual_rows)
                visual_rows.append(seg_text)
                if row_idx == self._row:
                    is_last_seg = seg_idx == len(segs) - 1
                    if s_col <= self._col < e_col or (is_last_seg and self._col == e_col):
                        cursor_vrow = vrow
                        cursor_vcol = cell_len(display_line[s_col : self._col])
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

        if not self.text and self._placeholder:
            return RenderedEditor([Text(self._placeholder[:width], style="dim")], (0, 0))
        return RenderedEditor([Text(row) for row in visible], (cursor_vrow, cursor_vcol))

    def _render_single_line(self, width: int) -> RenderedEditor:
        raw = self._lines[0] if self._lines else ""
        if not raw and self._placeholder:
            return RenderedEditor([Text(self._placeholder[:width], style="dim")], (0, 0))
        display = "•" * len(raw) if self._password else raw
        cursor_x = cell_len(display[: self._col])
        if cell_len(display) < width:
            return RenderedEditor([Text(display)], (0, cursor_x))
        # Horizontal window keeping cursor visible (O(N) incremental width)
        start = 0
        vis_cursor_x = cursor_x
        while start < self._col and vis_cursor_x >= width:
            vis_cursor_x -= max(0, cell_len(display[start]))
            start += 1
        end = start
        used = 0
        while end < len(display):
            w = max(0, cell_len(display[end]))
            if used + w > width:
                break
            used += w
            end += 1
        vis = display[start:end]
        return RenderedEditor([Text(vis)], (0, min(width - 1, vis_cursor_x)))
