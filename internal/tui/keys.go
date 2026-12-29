package tui

import (
	"bytes"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

var (
	pasteStartSeq = []byte("\x1b[200~")
	pasteEndSeq   = []byte("\x1b[201~")
)

// InputEvent is implemented by decoded terminal events (KeyEvent and PasteEvent).
type InputEvent interface {
	isInputEvent()
}

// KeyEvent represents a decoded keyboard press.
type KeyEvent struct {
	Key   string
	Rune  rune
	Ctrl  bool
	Alt   bool
	Shift bool
}

func (KeyEvent) isInputEvent() {}

// PasteEvent represents a bracketed paste payload with normalized LF newlines.
type PasteEvent struct {
	Text string
}

func (PasteEvent) isInputEvent() {}

var csiFinalMap = map[byte]string{
	'A': "up",
	'B': "down",
	'C': "right",
	'D': "left",
	'H': "home",
	'F': "end",
	'Z': "shift+tab",
}

var csiTildeMap = map[int]string{
	1: "home",
	2: "insert",
	3: "delete",
	4: "end",
	5: "pageup",
	6: "pagedown",
	7: "home",
	8: "end",
}

var ss3FinalMap = map[byte]string{
	'A': "up",
	'B': "down",
	'C': "right",
	'D': "left",
	'H': "home",
	'F': "end",
	'M': "enter",
}

func modifierFlags(mod int) (ctrl, alt, shift bool, prefix string) {
	bits := mod - 1
	if bits < 0 {
		bits = 0
	}
	var parts []string
	if bits&4 != 0 {
		ctrl = true
		parts = append(parts, "ctrl")
	}
	if bits&2 != 0 {
		alt = true
		parts = append(parts, "alt")
	}
	if bits&1 != 0 {
		shift = true
		parts = append(parts, "shift")
	}
	if len(parts) > 0 {
		prefix = strings.Join(parts, "+") + "+"
	}
	return ctrl, alt, shift, prefix
}

func decodeCSIu(params []int) (KeyEvent, bool) {
	if len(params) == 0 {
		return KeyEvent{}, false
	}
	cp := params[0]
	mod := 1
	if len(params) >= 2 {
		mod = params[1]
	}
	ctrl, alt, shift, prefix := modifierFlags(mod)

	switch cp {
	case 13:
		return KeyEvent{Key: prefix + "enter", Ctrl: ctrl, Alt: alt, Shift: shift}, true
	case 9:
		return KeyEvent{Key: prefix + "tab", Ctrl: ctrl, Alt: alt, Shift: shift}, true
	case 27:
		return KeyEvent{Key: prefix + "escape", Ctrl: ctrl, Alt: alt, Shift: shift}, true
	case 127, 8:
		return KeyEvent{Key: prefix + "backspace", Ctrl: ctrl, Alt: alt, Shift: shift}, true
	}

	if cp >= 0xD800 && cp <= 0xDFFF {
		return KeyEvent{}, false
	}
	if cp >= 32 && cp <= 0x10FFFF {
		r := rune(cp)
		if prefix == "" {
			return KeyEvent{Key: string(r), Rune: r}, true
		}
		if prefix == "shift+" && unicode.IsPrint(r) {
			up := unicode.ToUpper(r)
			return KeyEvent{Key: string(up), Rune: up, Shift: true}, true
		}
		lo := unicode.ToLower(r)
		return KeyEvent{Key: prefix + string(lo), Ctrl: ctrl, Alt: alt, Shift: shift}, true
	}
	return KeyEvent{}, false
}

func decodeCSI(paramStr string, final byte) (KeyEvent, bool) {
	var params []int
	eventType := 1
	if paramStr != "" {
		rawParts := strings.Split(paramStr, ";")
		for idx, part := range rawParts {
			subParts := strings.Split(part, ":")
			sub := subParts[0]
			if idx == 1 && len(subParts) >= 2 && subParts[1] != "" {
				if et, err := strconv.Atoi(subParts[1]); err == nil {
					eventType = et
				}
			}
			if sub == "" {
				params = append(params, 0)
			} else if v, err := strconv.Atoi(sub); err == nil && v >= 0 {
				params = append(params, v)
			} else {
				return KeyEvent{}, false
			}
		}
	}

	// Ignore Kitty key-release events (:3).
	if eventType == 3 {
		return KeyEvent{}, false
	}

	if final == 'u' {
		return decodeCSIu(params)
	}

	if final == '~' {
		if len(params) == 0 {
			return KeyEvent{}, false
		}
		// xterm modifyOtherKeys: ESC [ 27 ; mod ; codepoint ~
		if params[0] == 27 && len(params) >= 3 {
			return decodeCSIu([]int{params[2], params[1]})
		}
		base, ok := csiTildeMap[params[0]]
		if !ok {
			return KeyEvent{}, false
		}
		var ctrl, alt, shift bool
		var prefix string
		if len(params) >= 2 {
			ctrl, alt, shift, prefix = modifierFlags(params[1])
		}
		return KeyEvent{Key: prefix + base, Ctrl: ctrl, Alt: alt, Shift: shift}, true
	}

	base, ok := csiFinalMap[final]
	if !ok {
		return KeyEvent{}, false
	}
	if final == 'Z' {
		return KeyEvent{Key: "shift+tab", Shift: true}, true
	}
	var ctrl, alt, shift bool
	var prefix string
	if len(params) >= 2 {
		ctrl, alt, shift, prefix = modifierFlags(params[1])
	}
	return KeyEvent{Key: prefix + base, Ctrl: ctrl, Alt: alt, Shift: shift}, true
}

func utf8SeqLen(lead byte) int {
	switch {
	case lead < 0x80:
		return 1
	case lead&0xE0 == 0xC0:
		return 2
	case lead&0xF0 == 0xE0:
		return 3
	case lead&0xF8 == 0xF0:
		return 4
	default:
		return 1
	}
}

// KeyDecoder is an incremental byte-stream decoder producing KeyEvent and
// PasteEvent values from raw VT100 / ANSI / Kitty CSI-u terminal input.
type KeyDecoder struct {
	buf               []byte
	inPaste           bool
	pasteBuf          []byte
	discardingCSI     bool
	discardingStrEsc  bool
}

// NewKeyDecoder returns a fresh KeyDecoder.
func NewKeyDecoder() *KeyDecoder {
	return &KeyDecoder{}
}

// HasPendingEscape reports whether a lone ESC byte is buffered waiting for a
// follow-up escape sequence.
func (d *KeyDecoder) HasPendingEscape() bool {
	return !d.inPaste && len(d.buf) == 1 && d.buf[0] == 0x1b
}

// FlushEscape emits a lone buffered ESC as an escape KeyEvent (typically called
// after a short timeout).
func (d *KeyDecoder) FlushEscape() []InputEvent {
	if d.HasPendingEscape() {
		d.buf = d.buf[:0]
		return []InputEvent{KeyEvent{Key: "escape"}}
	}
	return nil
}

// Feed appends raw terminal bytes and returns all complete decoded events.
func (d *KeyDecoder) Feed(data []byte) []InputEvent {
	if len(data) == 0 {
		return nil
	}
	d.buf = append(d.buf, data...)
	var events []InputEvent

	for len(d.buf) > 0 {
		if d.discardingStrEsc {
			if !d.consumeStringDiscard() {
				break
			}
			continue
		}
		if d.discardingCSI {
			if !d.consumeCSIDiscard() {
				break
			}
			continue
		}
		if d.inPaste {
			if !d.consumePaste(&events) {
				break
			}
			continue
		}

		b0 := d.buf[0]
		if b0 == 0x1b {
			if !d.consumeEscape(&events) {
				break
			}
			continue
		}
		if b0 < 0x80 {
			d.buf = d.buf[1:]
			events = append(events, decodeASCII(b0))
			continue
		}

		need := utf8SeqLen(b0)
		if len(d.buf) < need {
			break
		}
		r, size := utf8.DecodeRune(d.buf[:need])
		d.buf = d.buf[size:]
		events = append(events, KeyEvent{Key: string(r), Rune: r})
	}

	return events
}

func (d *KeyDecoder) consumePaste(events *[]InputEvent) bool {
	idx := bytes.Index(d.buf, pasteEndSeq)
	if idx != -1 {
		d.pasteBuf = append(d.pasteBuf, d.buf[:idx]...)
		d.buf = d.buf[idx+len(pasteEndSeq):]
		text := string(d.pasteBuf)
		d.pasteBuf = d.pasteBuf[:0]
		d.inPaste = false
		if text != "" {
			text = strings.ReplaceAll(text, "\r\n", "\n")
			text = strings.ReplaceAll(text, "\r", "\n")
			*events = append(*events, PasteEvent{Text: text})
		}
		return true
	}
	keep := len(pasteEndSeq) - 1
	if len(d.buf) > keep {
		d.pasteBuf = append(d.pasteBuf, d.buf[:len(d.buf)-keep]...)
		d.buf = d.buf[len(d.buf)-keep:]
	}
	return false
}

func (d *KeyDecoder) consumeEscape(events *[]InputEvent) bool {
	if len(d.buf) < 2 {
		return false
	}
	b1 := d.buf[1]
	switch b1 {
	case '[':
		return d.consumeCSI(events)
	case ']', 'P', '_':
		d.buf = d.buf[2:]
		d.discardingStrEsc = true
		return d.consumeStringDiscard()
	case 'O':
		if len(d.buf) < 3 {
			return false
		}
		final := d.buf[2]
		d.buf = d.buf[3:]
		if name, ok := ss3FinalMap[final]; ok {
			*events = append(*events, KeyEvent{Key: name})
		}
		return true
	case 0x1b:
		d.buf = d.buf[1:]
		*events = append(*events, KeyEvent{Key: "escape"})
		return true
	}
	if b1 >= 0x80 {
		need := utf8SeqLen(b1)
		if len(d.buf) < 1+need {
			return false
		}
		d.buf = d.buf[1+need:]
		return true
	}
	// Alt + ASCII key.
	d.buf = d.buf[2:]
	switch {
	case b1 == 13 || b1 == 10:
		*events = append(*events, KeyEvent{Key: "alt+enter", Alt: true})
	case b1 == 127 || b1 == 8:
		*events = append(*events, KeyEvent{Key: "alt+backspace", Alt: true})
	case b1 >= 32 && b1 < 127:
		ch := strings.ToLower(string(rune(b1)))
		*events = append(*events, KeyEvent{Key: "alt+" + ch, Alt: true})
	}
	return true
}

func (d *KeyDecoder) consumeStringDiscard() bool {
	for i := 0; i < len(d.buf); i++ {
		b := d.buf[i]
		if b == 0x07 {
			d.buf = d.buf[i+1:]
			d.discardingStrEsc = false
			return true
		}
		if b == 0x1b {
			if i+1 >= len(d.buf) {
				d.buf = d.buf[i:]
				return false
			}
			if d.buf[i+1] == '\\' {
				d.buf = d.buf[i+2:]
				d.discardingStrEsc = false
				return true
			}
		}
	}
	d.buf = d.buf[:0]
	return false
}

func (d *KeyDecoder) consumeCSIDiscard() bool {
	for i, b := range d.buf {
		if b >= 0x40 && b <= 0x7E {
			d.buf = d.buf[i+1:]
			d.discardingCSI = false
			return true
		}
		if b == 0x1b || b < 0x20 {
			d.buf = d.buf[i:]
			d.discardingCSI = false
			return true
		}
	}
	d.buf = d.buf[:0]
	return false
}

func (d *KeyDecoder) consumeCSI(events *[]InputEvent) bool {
	if bytes.HasPrefix(d.buf, pasteStartSeq) {
		d.buf = d.buf[len(pasteStartSeq):]
		d.inPaste = true
		d.pasteBuf = d.pasteBuf[:0]
		return true
	}
	// X10 mouse report: ESC [ M <btn> <x> <y>
	if len(d.buf) >= 3 && d.buf[2] == 'M' {
		if len(d.buf) < 6 {
			return false
		}
		d.buf = d.buf[6:]
		return true
	}
	limit := len(d.buf)
	if limit > 32 {
		limit = 32
	}
	for i := 2; i < limit; i++ {
		b := d.buf[i]
		if b >= 0x40 && b <= 0x7E {
			paramStr := string(d.buf[2:i])
			d.buf = d.buf[i+1:]
			if ev, ok := decodeCSI(paramStr, b); ok {
				*events = append(*events, ev)
			}
			return true
		}
	}
	if len(d.buf) >= 32 {
		d.buf = d.buf[2:]
		d.discardingCSI = true
		return d.consumeCSIDiscard()
	}
	return false
}

func decodeASCII(b byte) KeyEvent {
	switch b {
	case 0:
		return KeyEvent{Key: "ctrl+@", Ctrl: true}
	case 8, 127:
		return KeyEvent{Key: "backspace"}
	case 9:
		return KeyEvent{Key: "tab"}
	case 10:
		return KeyEvent{Key: "ctrl+j", Ctrl: true}
	case 13:
		return KeyEvent{Key: "enter"}
	case 27:
		return KeyEvent{Key: "escape"}
	}
	if b >= 1 && b <= 26 {
		ch := string(rune('a' + b - 1))
		return KeyEvent{Key: "ctrl+" + ch, Ctrl: true}
	}
	r := rune(b)
	return KeyEvent{Key: string(r), Rune: r}
}
