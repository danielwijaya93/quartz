"""Compact, zero-dependency pure-Python VT100/ANSI screen buffer emulator.

Supports:
- Printable UTF-8 characters (with simple East Asian wide & combining handling)
- C0 controls: \\r, \\n, \\b, \\t (and ignores BEL)
- CSI cursor movement: A, B, C, D, E, F, G, H, f, d, s, u
- CSI erase: J (0, 1, 2, 3), K (0, 1, 2), X (erase chars), P (delete chars)
- CSI scrolling region: r (DECSTBM), S (SU), T (SD), L (IL), M (DL)
- SGR (m) stripped cleanly
- DEC private modes: ?2026h/l, ?25h/l, ?2004h/l, ?1049h/l, ?47h/l, ?1047h/l
- OSC sequences (terminated by BEL or ST), DCS/APC/PM/SOS sequences
- ESC save/restore cursor (7/8), reverse index (M), reset (c), keypad modes
- Pending-wrap (delayed autowrap) so full-width lines do not emit extra blanks
"""

from __future__ import annotations

import codecs
import unicodedata


def _char_width(ch: str) -> int:
    if not ch:
        return 0
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


class VT100Screen:
    """Minimal VT100/xterm screen buffer producing a ``rows x cols`` grid."""

    def __init__(self, rows: int = 32, cols: int = 120) -> None:
        self.rows = rows
        self.cols = cols
        self._buf: list[list[str]] = self._blank_buf()
        self._alt_buf: list[list[str]] | None = None
        self._saved_main: tuple[int, int, bool] | None = None
        self._row = 0
        self._col = 0
        self._wrap_pending = False
        self._saved_cursor: tuple[int, int] = (0, 0)
        self._scroll_top = 0
        self._scroll_bottom = rows - 1
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")

        # Parser states: "ground", "esc", "csi", "osc", "osc_esc", "str", "str_esc", "charset"
        self._state = "ground"
        self._csi_buf = ""

    def _blank_buf(self) -> list[list[str]]:
        return [[" "] * self.cols for _ in range(self.rows)]

    @property
    def cursor(self) -> tuple[int, int]:
        """Current 0-indexed cursor position ``(row, col)``."""
        return (self._row, self._col)

    @property
    def lines(self) -> list[str]:
        """All rows as right-trimmed strings."""
        return ["".join(r).rstrip() for r in self._buf]

    @property
    def raw_lines(self) -> list[str]:
        """All rows at exact ``cols`` width."""
        return ["".join(r) for r in self._buf]

    def text(self) -> str:
        """Full screen as newline-joined right-trimmed rows."""
        return "\n".join(self.lines)

    def feed(self, data: bytes | str) -> None:
        """Feed raw PTY output bytes (or already-decoded text) into the screen."""
        if isinstance(data, (bytes, bytearray)):
            text = self._decoder.decode(data, final=False)
        else:
            text = data
        for ch in text:
            self._process_char(ch)

    def _process_char(self, ch: str) -> None:
        state = self._state
        if state == "ground":
            code = ord(ch)
            if code == 0x1B:
                self._state = "esc"
            elif code == 0x0D:  # \r
                self._col = 0
                self._wrap_pending = False
            elif code == 0x0A or code == 0x0B or code == 0x0C:  # \n, \v, \f
                self._linefeed()
                self._wrap_pending = False
            elif code == 0x08:  # \b
                if self._wrap_pending:
                    self._wrap_pending = False
                elif self._col > 0:
                    self._col -= 1
            elif code == 0x09:  # \t
                self._wrap_pending = False
                next_tab = min(self.cols - 1, ((self._col // 8) + 1) * 8)
                self._col = next_tab
            elif code < 0x20 or code == 0x7F:
                pass  # Ignore BEL, NUL, and other C0/DEL controls.
            else:
                self._put_char(ch)
            return

        if state == "esc":
            if ch == "[":
                self._csi_buf = ""
                self._state = "csi"
            elif ch == "]":
                self._state = "osc"
            elif ch in ("P", "_", "^", "X"):
                self._state = "str"
            elif ch in ("(", ")", "*", "+", "-", ".", "/"):
                self._state = "charset"
            elif ch == "7":
                self._saved_cursor = (self._row, self._col)
                self._state = "ground"
            elif ch == "8":
                r, c = self._saved_cursor
                self._row = max(0, min(self.rows - 1, r))
                self._col = max(0, min(self.cols - 1, c))
                self._wrap_pending = False
                self._state = "ground"
            elif ch == "M":
                if self._row == self._scroll_top:
                    self._scroll_down(1)
                elif self._row > 0:
                    self._row -= 1
                self._wrap_pending = False
                self._state = "ground"
            elif ch == "c":
                self._buf = self._blank_buf()
                self._row = 0
                self._col = 0
                self._wrap_pending = False
                self._scroll_top = 0
                self._scroll_bottom = self.rows - 1
                self._state = "ground"
            else:
                self._state = "ground"
            return

        if state == "charset":
            self._state = "ground"
            return

        if state == "osc":
            if ch == "\x07":
                self._state = "ground"
            elif ch == "\x1b":
                self._state = "osc_esc"
            return

        if state == "osc_esc":
            if ch == "\\":
                self._state = "ground"
            elif ch == "\x1b":
                self._state = "osc_esc"
            else:
                self._state = "osc"
            return

        if state == "str":
            if ch == "\x1b":
                self._state = "str_esc"
            return

        if state == "str_esc":
            if ch == "\\":
                self._state = "ground"
            elif ch == "\x1b":
                self._state = "str_esc"
            else:
                self._state = "str"
            return

        if state == "csi":
            code = ord(ch)
            if 0x40 <= code <= 0x7E:
                self._dispatch_csi(self._csi_buf, ch)
                self._csi_buf = ""
                self._state = "ground"
            elif code == 0x1B:
                self._csi_buf = ""
                self._state = "esc"
            else:
                self._csi_buf += ch

    def _put_char(self, ch: str) -> None:
        w = _char_width(ch)
        if w == 0:
            return
        if self._wrap_pending:
            self._col = 0
            self._linefeed()
            self._wrap_pending = False
        if self._col + w > self.cols and w == 2:
            self._buf[self._row][self._col] = " "
            self._col = 0
            self._linefeed()
        row = self._buf[self._row]
        if self._col < self.cols:
            row[self._col] = ch
            if w == 2 and self._col + 1 < self.cols:
                row[self._col + 1] = ""
        if self._col + w >= self.cols:
            self._col = self.cols - 1
            self._wrap_pending = True
        else:
            self._col += w

    def _linefeed(self) -> None:
        if self._row == self._scroll_bottom:
            self._scroll_up(1)
        elif self._row < self.rows - 1:
            self._row += 1

    def _scroll_up(self, n: int) -> None:
        top, bot = self._scroll_top, self._scroll_bottom
        n = min(n, bot - top + 1)
        for _ in range(n):
            del self._buf[top]
            self._buf.insert(bot, [" "] * self.cols)

    def _scroll_down(self, n: int) -> None:
        top, bot = self._scroll_top, self._scroll_bottom
        n = min(n, bot - top + 1)
        for _ in range(n):
            del self._buf[bot]
            self._buf.insert(top, [" "] * self.cols)

    def _parse_params(self, raw: str) -> list[int]:
        if not raw:
            return []
        parts = raw.split(";")
        out: list[int] = []
        for p in parts:
            if not p:
                out.append(0)
            else:
                try:
                    out.append(int(p))
                except ValueError:
                    out.append(0)
        return out

    def _dispatch_csi(self, raw: str, final: str) -> None:
        # Handle DEC private modes (?2026h/l, ?25h/l, ?2004h/l, ?1049h/l, ...)
        if raw.startswith("?"):
            modes = self._parse_params(raw[1:])
            if final in ("h", "l"):
                enable = final == "h"
                for m in modes:
                    if m in (1049, 1047, 47):
                        if enable and self._alt_buf is None:
                            self._alt_buf = self._buf
                            self._saved_main = (self._row, self._col, self._wrap_pending)
                            self._buf = self._blank_buf()
                            self._row = 0
                            self._col = 0
                            self._wrap_pending = False
                        elif not enable and self._alt_buf is not None:
                            self._buf = self._alt_buf
                            self._alt_buf = None
                            if self._saved_main is not None:
                                self._row, self._col, self._wrap_pending = self._saved_main
                                self._saved_main = None
                    # ?2026 (sync output), ?25 (cursor visibility), ?2004 (bracketed paste)
                    # are accepted as no-ops on the character grid.
            return

        # Ignore other private prefixes like >, <, =, !
        if raw and raw[0] in "><=!":
            return

        params = self._parse_params(raw)
        p0 = params[0] if params else 0
        p1 = params[1] if len(params) > 1 else 0

        if final == "m":
            return  # SGR color/style stripped.
        if final == "A":  # CUU
            n = p0 if p0 > 0 else 1
            self._row = max(self._scroll_top if self._row >= self._scroll_top else 0, self._row - n)
            self._wrap_pending = False
        elif final == "B":  # CUD
            n = p0 if p0 > 0 else 1
            self._row = min(self._scroll_bottom if self._row <= self._scroll_bottom else self.rows - 1, self._row + n)
            self._wrap_pending = False
        elif final == "C":  # CUF
            n = p0 if p0 > 0 else 1
            self._col = min(self.cols - 1, self._col + n)
            self._wrap_pending = False
        elif final == "D":  # CUB
            n = p0 if p0 > 0 else 1
            self._col = max(0, self._col - n)
            self._wrap_pending = False
        elif final == "E":  # CNL
            n = p0 if p0 > 0 else 1
            self._row = min(self.rows - 1, self._row + n)
            self._col = 0
            self._wrap_pending = False
        elif final == "F":  # CPL
            n = p0 if p0 > 0 else 1
            self._row = max(0, self._row - n)
            self._col = 0
            self._wrap_pending = False
        elif final == "G":  # CHA
            col = (p0 if p0 > 0 else 1) - 1
            self._col = max(0, min(self.cols - 1, col))
            self._wrap_pending = False
        elif final == "d":  # VPA
            row = (p0 if p0 > 0 else 1) - 1
            self._row = max(0, min(self.rows - 1, row))
            self._wrap_pending = False
        elif final in ("H", "f"):  # CUP / HVP
            row = (p0 if p0 > 0 else 1) - 1
            col = (p1 if p1 > 0 else 1) - 1
            self._row = max(0, min(self.rows - 1, row))
            self._col = max(0, min(self.cols - 1, col))
            self._wrap_pending = False
        elif final == "J":  # ED
            mode = p0
            if mode == 0:
                for c in range(self._col, self.cols):
                    self._buf[self._row][c] = " "
                for r in range(self._row + 1, self.rows):
                    self._buf[r] = [" "] * self.cols
            elif mode == 1:
                for r in range(0, self._row):
                    self._buf[r] = [" "] * self.cols
                for c in range(0, self._col + 1):
                    self._buf[self._row][c] = " "
            elif mode in (2, 3):
                self._buf = self._blank_buf()
            self._wrap_pending = False
        elif final == "K":  # EL
            mode = p0
            if mode == 0:
                for c in range(self._col, self.cols):
                    self._buf[self._row][c] = " "
            elif mode == 1:
                for c in range(0, self._col + 1):
                    self._buf[self._row][c] = " "
            elif mode == 2:
                self._buf[self._row] = [" "] * self.cols
            self._wrap_pending = False
        elif final == "X":  # ECH
            n = p0 if p0 > 0 else 1
            for c in range(self._col, min(self.cols, self._col + n)):
                self._buf[self._row][c] = " "
        elif final == "P":  # DCH
            n = p0 if p0 > 0 else 1
            row = self._buf[self._row]
            del row[self._col : self._col + n]
            row.extend([" "] * (self.cols - len(row)))
        elif final == "S":  # SU
            self._scroll_up(p0 if p0 > 0 else 1)
        elif final == "T":  # SD
            self._scroll_down(p0 if p0 > 0 else 1)
        elif final == "L":  # IL
            if self._scroll_top <= self._row <= self._scroll_bottom:
                n = min(p0 if p0 > 0 else 1, self._scroll_bottom - self._row + 1)
                for _ in range(n):
                    del self._buf[self._scroll_bottom]
                    self._buf.insert(self._row, [" "] * self.cols)
        elif final == "M":  # DL
            if self._scroll_top <= self._row <= self._scroll_bottom:
                n = min(p0 if p0 > 0 else 1, self._scroll_bottom - self._row + 1)
                for _ in range(n):
                    del self._buf[self._row]
                    self._buf.insert(self._scroll_bottom, [" "] * self.cols)
        elif final == "r":  # DECSTBM
            top = (p0 if p0 > 0 else 1) - 1
            bot = (p1 if p1 > 0 else self.rows) - 1
            if 0 <= top < bot < self.rows:
                self._scroll_top = top
                self._scroll_bottom = bot
            else:
                self._scroll_top = 0
                self._scroll_bottom = self.rows - 1
            self._row = 0
            self._col = 0
            self._wrap_pending = False
        elif final == "s":
            self._saved_cursor = (self._row, self._col)
        elif final == "u":
            r, c = self._saved_cursor
            self._row = max(0, min(self.rows - 1, r))
            self._col = max(0, min(self.cols - 1, c))
            self._wrap_pending = False
