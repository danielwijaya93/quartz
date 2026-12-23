"""VT100 / ANSI / Kitty CSI-u key and bracketed-paste decoder for NativeDock."""

from __future__ import annotations

from dataclasses import dataclass

_PASTE_START = b"\x1b[200~"
_PASTE_END = b"\x1b[201~"

_CSI_FINAL: dict[str, str] = {
    "A": "up",
    "B": "down",
    "C": "right",
    "D": "left",
    "H": "home",
    "F": "end",
    "Z": "shift+tab",
}

_CSI_TILDE: dict[int, str] = {
    1: "home",
    2: "insert",
    3: "delete",
    4: "end",
    5: "pageup",
    6: "pagedown",
    7: "home",
    8: "end",
}

_SS3_FINAL: dict[str, str] = {
    "A": "up",
    "B": "down",
    "C": "right",
    "D": "left",
    "H": "home",
    "F": "end",
    "M": "enter",
}

_CTRL_SPECIAL: dict[int, str] = {
    0: "ctrl+@",
    8: "backspace",
    9: "tab",
    10: "ctrl+j",
    13: "enter",
    27: "escape",
    127: "backspace",
}


@dataclass(frozen=True, slots=True)
class KeyEvent:
    """Decoded keyboard press."""

    key: str
    text: str = ""


@dataclass(frozen=True, slots=True)
class PasteEvent:
    """Bracketed paste payload."""

    text: str


type InputEvent = KeyEvent | PasteEvent


def _modifier_prefix(mod: int) -> str:
    """Convert xterm/Kitty modifier integer (1-based bitmask) into a key prefix."""
    bits = max(0, mod - 1)
    parts: list[str] = []
    if bits & 4:
        parts.append("ctrl")
    if bits & 2:
        parts.append("alt")
    if bits & 1:
        parts.append("shift")
    return "+".join(parts) + "+" if parts else ""


def _decode_csi_u(params: list[int]) -> KeyEvent | None:
    """Decode Kitty CSI-u sequence ``ESC [ codepoint ; modifier u``."""
    if not params:
        return None
    cp = params[0]
    mod = params[1] if len(params) >= 2 else 1
    prefix = _modifier_prefix(mod)
    if cp == 13:
        return KeyEvent(f"{prefix}enter")
    if cp == 9:
        return KeyEvent(f"{prefix}tab")
    if cp == 27:
        return KeyEvent(f"{prefix}escape")
    if cp in (127, 8):
        return KeyEvent(f"{prefix}backspace")
    if 0xD800 <= cp <= 0xDFFF:
        return None
    if 32 <= cp <= 0x10FFFF:
        ch = chr(cp)
        if not prefix:
            return KeyEvent(ch, text=ch)
        if prefix == "shift+" and ch.isprintable():
            return KeyEvent(ch.upper(), text=ch.upper())
        return KeyEvent(f"{prefix}{ch.lower()}")
    return None


def _decode_csi(param_str: str, final: str) -> KeyEvent | None:
    """Decode a complete CSI sequence ``ESC [ <params> <final>``."""
    raw_parts = param_str.split(";") if param_str else []
    params: list[int] = []
    event_type = 1
    for idx, part in enumerate(raw_parts):
        sub_parts = part.split(":")
        sub = sub_parts[0]
        if idx == 1 and len(sub_parts) >= 2 and sub_parts[1].isdigit():
            event_type = int(sub_parts[1])
        if not sub:
            params.append(0)
        elif sub.isdigit():
            params.append(int(sub))
        else:
            return None

    # Ignore Kitty key-release events (:3).
    if event_type == 3:
        return None

    if final == "u":
        return _decode_csi_u(params)

    if final == "~":
        if not params:
            return None
        # xterm modifyOtherKeys: ESC [ 27 ; mod ; codepoint ~
        if params[0] == 27 and len(params) >= 3:
            return _decode_csi_u([params[2], params[1]])
        base = _CSI_TILDE.get(params[0])
        if base is None:
            return None
        prefix = _modifier_prefix(params[1]) if len(params) >= 2 else ""
        return KeyEvent(f"{prefix}{base}")

    base = _CSI_FINAL.get(final)
    if base is None:
        return None
    if final == "Z":
        return KeyEvent("shift+tab")
    prefix = _modifier_prefix(params[1]) if len(params) >= 2 else ""
    return KeyEvent(f"{prefix}{base}")


def _utf8_seq_len(lead: int) -> int:
    if lead < 0x80:
        return 1
    if (lead & 0xE0) == 0xC0:
        return 2
    if (lead & 0xF0) == 0xE0:
        return 3
    if (lead & 0xF8) == 0xF0:
        return 4
    return 1


class KeyDecoder:
    """Incremental byte-stream decoder producing KeyEvent and PasteEvent items."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._in_paste = False
        self._paste_buf = bytearray()
        self._discarding_csi = False
        self._discarding_string_esc = False

    @property
    def has_pending_escape(self) -> bool:
        """True when a lone ESC byte is buffered waiting for a follow-up sequence."""
        return not self._in_paste and self._buf == b"\x1b"

    def flush_escape(self) -> list[InputEvent]:
        """Emit a lone buffered ESC as an escape key event (called after timeout)."""
        if self.has_pending_escape:
            self._buf.clear()
            return [KeyEvent("escape")]
        return []

    def feed(self, data: bytes) -> list[InputEvent]:
        """Feed raw terminal bytes and return any complete decoded events."""
        if not data:
            return []
        self._buf.extend(data)
        events: list[InputEvent] = []
        while self._buf:
            if self._discarding_string_esc:
                if not self._consume_string_discard():
                    break
                continue
            if self._discarding_csi:
                if not self._consume_csi_discard():
                    break
                continue
            if self._in_paste:
                if not self._consume_paste(events):
                    break
                continue
            b0 = self._buf[0]
            if b0 == 0x1B:
                if not self._consume_escape(events):
                    break
                continue
            if b0 < 0x80:
                del self._buf[0]
                events.append(self._decode_ascii(b0))
                continue
            need = _utf8_seq_len(b0)
            if len(self._buf) < need:
                break
            chunk = bytes(self._buf[:need])
            del self._buf[:need]
            text = chunk.decode("utf-8", errors="replace")
            if text:
                events.append(KeyEvent(text, text=text))
        return events

    def _consume_paste(self, events: list[InputEvent]) -> bool:
        idx = self._buf.find(_PASTE_END)
        if idx != -1:
            self._paste_buf.extend(self._buf[:idx])
            del self._buf[: idx + len(_PASTE_END)]
            text = self._paste_buf.decode("utf-8", errors="replace")
            self._paste_buf.clear()
            self._in_paste = False
            if text:
                events.append(PasteEvent(text.replace("\r\n", "\n").replace("\r", "\n")))
            return True
        keep = len(_PASTE_END) - 1
        if len(self._buf) > keep:
            self._paste_buf.extend(self._buf[:-keep])
            del self._buf[:-keep]
        return False

    def _consume_escape(self, events: list[InputEvent]) -> bool:
        if len(self._buf) < 2:
            return False
        b1 = self._buf[1]
        if b1 == ord("["):
            return self._consume_csi(events)
        if b1 in (ord("]"), ord("P"), ord("_")):
            del self._buf[:2]
            self._discarding_string_esc = True
            return self._consume_string_discard()
        if b1 == ord("O"):
            if len(self._buf) < 3:
                return False
            final = chr(self._buf[2])
            del self._buf[:3]
            name = _SS3_FINAL.get(final)
            if name is not None:
                events.append(KeyEvent(name))
            return True
        if b1 == 0x1B:
            del self._buf[0]
            events.append(KeyEvent("escape"))
            return True
        if b1 >= 0x80:
            need = _utf8_seq_len(b1)
            if len(self._buf) < 1 + need:
                return False
            del self._buf[: 1 + need]
            return True
        # Alt + key (ESC followed by a single ASCII byte)
        del self._buf[:2]
        if b1 in (13, 10):
            events.append(KeyEvent("alt+enter"))
        elif b1 in (127, 8):
            events.append(KeyEvent("alt+backspace"))
        elif 32 <= b1 < 127:
            events.append(KeyEvent(f"alt+{chr(b1).lower()}"))
        return True

    def _consume_string_discard(self) -> bool:
        """Discard OSC/DCS/APC string payload until BEL (0x07) or ST (ESC \\)."""
        buf = self._buf
        i = 0
        n = len(buf)
        while i < n:
            b = buf[i]
            if b == 0x07:
                del buf[: i + 1]
                self._discarding_string_esc = False
                return True
            if b == 0x1B:
                if i + 1 >= n:
                    del buf[:i]
                    return False
                if buf[i + 1] == ord("\\"):
                    del buf[: i + 2]
                    self._discarding_string_esc = False
                    return True
            i += 1
        del buf[:]
        return False

    def _consume_csi_discard(self) -> bool:
        """Discard remaining bytes of an overlong/invalid CSI sequence until its final byte."""
        buf = self._buf
        for i, byte in enumerate(buf):
            if 0x40 <= byte <= 0x7E:
                del buf[: i + 1]
                self._discarding_csi = False
                return True
            if byte == 0x1B or byte < 0x20:
                del buf[:i]
                self._discarding_csi = False
                return True
        del buf[:]
        return False

    def _consume_csi(self, events: list[InputEvent]) -> bool:
        if self._buf.startswith(_PASTE_START):
            del self._buf[: len(_PASTE_START)]
            self._in_paste = True
            self._paste_buf.clear()
            return True
        # X10 mouse report: ESC [ M <btn> <x> <y> (6 bytes total).
        if len(self._buf) >= 3 and self._buf[2] == ord("M"):
            if len(self._buf) < 6:
                return False
            del self._buf[:6]
            return True
        # Scan until final byte in 0x40..0x7E
        limit = min(len(self._buf), 32)
        for i in range(2, limit):
            byte = self._buf[i]
            if 0x40 <= byte <= 0x7E:
                param_str = bytes(self._buf[2:i]).decode("ascii", errors="ignore")
                final = chr(byte)
                del self._buf[: i + 1]
                evt = _decode_csi(param_str, final)
                if evt is not None:
                    events.append(evt)
                return True
        if len(self._buf) >= 32:
            del self._buf[:2]
            self._discarding_csi = True
            return self._consume_csi_discard()
        return False

    @staticmethod
    def _decode_ascii(byte: int) -> KeyEvent:
        special = _CTRL_SPECIAL.get(byte)
        if special is not None:
            return KeyEvent(special)
        if 1 <= byte <= 26:
            return KeyEvent(f"ctrl+{chr(ord('a') + byte - 1)}")
        ch = chr(byte)
        return KeyEvent(ch, text=ch)
