package tui

import (
	"strings"
	"unicode"
)

const editorTabWidth = 4

type undoSnap struct {
	buf    []rune
	cursor int
}

// TextBuffer is a multi-line (or single-line) rune buffer with soft wrapping
// and standard terminal editing actions matching Quartz's native_editor.py.
type TextBuffer struct {
	buf       []rune
	cursor    int
	multiline bool
	undoStack []undoSnap
}

// NewTextBuffer returns a new empty multi-line TextBuffer.
func NewTextBuffer() *TextBuffer {
	return &TextBuffer{multiline: true}
}

// NewSingleLineTextBuffer returns a single-line TextBuffer (newlines collapse to spaces).
func NewSingleLineTextBuffer() *TextBuffer {
	return &TextBuffer{multiline: false}
}

func (b *TextBuffer) pushUndo() {
	if n := len(b.undoStack); n > 0 && string(b.undoStack[n-1].buf) == string(b.buf) {
		return
	}
	cp := make([]rune, len(b.buf))
	copy(cp, b.buf)
	b.undoStack = append(b.undoStack, undoSnap{buf: cp, cursor: b.cursor})
	if len(b.undoStack) > 50 {
		b.undoStack = append([]undoSnap(nil), b.undoStack[len(b.undoStack)-50:]...)
	}
}

// Undo restores the previous text snapshot (Ctrl+Z).
func (b *TextBuffer) Undo() bool {
	if len(b.undoStack) == 0 {
		return false
	}
	snap := b.undoStack[len(b.undoStack)-1]
	b.undoStack = b.undoStack[:len(b.undoStack)-1]
	b.buf = snap.buf
	if snap.cursor > len(b.buf) {
		b.cursor = len(b.buf)
	} else {
		b.cursor = snap.cursor
	}
	return true
}

// Text returns the full buffer contents as a UTF-8 string.
func (b *TextBuffer) Text() string {
	return string(b.buf)
}

// Cursor returns the current rune cursor offset in [0, len].
func (b *TextBuffer) Cursor() int {
	return b.cursor
}

// SetText replaces the buffer contents and places the cursor at the end.
func (b *TextBuffer) SetText(s string) {
	cleaned := normalizeNewlines(s, b.multiline)
	b.buf = []rune(cleaned)
	b.cursor = len(b.buf)
}

// Clear empties the buffer and resets the cursor to 0.
func (b *TextBuffer) Clear() {
	if len(b.buf) > 0 {
		b.pushUndo()
	}
	b.buf = nil
	b.cursor = 0
}

// InsertText inserts text at the cursor, normalizing CRLF/CR to LF.
func (b *TextBuffer) InsertText(s string) {
	if s == "" {
		return
	}
	b.pushUndo()
	cleaned := normalizeNewlines(s, b.multiline)
	ins := []rune(cleaned)
	out := make([]rune, 0, len(b.buf)+len(ins))
	out = append(out, b.buf[:b.cursor]...)
	out = append(out, ins...)
	out = append(out, b.buf[b.cursor:]...)
	b.buf = out
	b.cursor += len(ins)
}

// InsertNewline inserts a newline at the cursor in multi-line mode.
func (b *TextBuffer) InsertNewline() {
	if !b.multiline {
		return
	}
	b.InsertText("\n")
}

// ReplaceRange replaces rune slice [start, end) with s and moves cursor after s.
func (b *TextBuffer) ReplaceRange(start, end int, s string) {
	if start < 0 {
		start = 0
	}
	if end > len(b.buf) {
		end = len(b.buf)
	}
	if start > end {
		start, end = end, start
	}
	b.pushUndo()
	cleaned := normalizeNewlines(s, b.multiline)
	ins := []rune(cleaned)
	out := make([]rune, 0, len(b.buf)-(end-start)+len(ins))
	out = append(out, b.buf[:start]...)
	out = append(out, ins...)
	out = append(out, b.buf[end:]...)
	b.buf = out
	b.cursor = start + len(ins)
}

// Backspace deletes the rune immediately before the cursor.
func (b *TextBuffer) Backspace() bool {
	if b.cursor == 0 {
		return false
	}
	b.pushUndo()
	b.buf = append(b.buf[:b.cursor-1], b.buf[b.cursor:]...)
	b.cursor--
	return true
}

// Delete deletes the rune at the cursor (forward delete).
func (b *TextBuffer) Delete() bool {
	if b.cursor >= len(b.buf) {
		return false
	}
	b.pushUndo()
	b.buf = append(b.buf[:b.cursor], b.buf[b.cursor+1:]...)
	return true
}

// DeleteWordBack deletes the previous word (and trailing whitespace) before the cursor (Ctrl+W).
func (b *TextBuffer) DeleteWordBack() bool {
	if b.cursor == 0 {
		return false
	}
	b.pushUndo()
	i := b.cursor
	for i > 0 && unicode.IsSpace(b.buf[i-1]) && b.buf[i-1] != '\n' {
		i--
	}
	if i == b.cursor && b.buf[i-1] == '\n' {
		i--
	} else {
		for i > 0 && !unicode.IsSpace(b.buf[i-1]) {
			i--
		}
	}
	b.buf = append(b.buf[:i], b.buf[b.cursor:]...)
	b.cursor = i
	return true
}

// KillToStart deletes from the start of the current logical line to the cursor (Ctrl+U).
func (b *TextBuffer) KillToStart() bool {
	ls := b.lineStart(b.cursor)
	if ls == b.cursor {
		return false
	}
	b.pushUndo()
	b.buf = append(b.buf[:ls], b.buf[b.cursor:]...)
	b.cursor = ls
	return true
}

// KillToEnd deletes from the cursor to the end of the current logical line,
// or joins with the next line if already at end of line (Ctrl+K).
func (b *TextBuffer) KillToEnd() bool {
	le := b.lineEnd(b.cursor)
	if b.cursor < le {
		b.pushUndo()
		b.buf = append(b.buf[:b.cursor], b.buf[le:]...)
		return true
	}
	return b.Delete()
}

// MoveLeft moves the cursor one rune left.
func (b *TextBuffer) MoveLeft() {
	if b.cursor > 0 {
		b.cursor--
	}
}

// MoveRight moves the cursor one rune right.
func (b *TextBuffer) MoveRight() {
	if b.cursor < len(b.buf) {
		b.cursor++
	}
}

// MoveWordLeft moves the cursor to the start of the previous word.
func (b *TextBuffer) MoveWordLeft() {
	if b.cursor == 0 {
		return
	}
	i := b.cursor
	for i > 0 && unicode.IsSpace(b.buf[i-1]) {
		i--
	}
	for i > 0 && !unicode.IsSpace(b.buf[i-1]) {
		i--
	}
	b.cursor = i
}

// MoveWordRight moves the cursor past the next word and following whitespace.
func (b *TextBuffer) MoveWordRight() {
	if b.cursor >= len(b.buf) {
		return
	}
	i := b.cursor
	for i < len(b.buf) && !unicode.IsSpace(b.buf[i]) {
		i++
	}
	for i < len(b.buf) && unicode.IsSpace(b.buf[i]) {
		i++
	}
	b.cursor = i
}

// Home moves the cursor to the start of the current logical line.
func (b *TextBuffer) Home() {
	b.cursor = b.lineStart(b.cursor)
}

// End moves the cursor to the end of the current logical line.
func (b *TextBuffer) End() {
	b.cursor = b.lineEnd(b.cursor)
}

// MoveUp moves the cursor to the previous logical line, clamping column.
// Returns false if already on the first line.
func (b *TextBuffer) MoveUp() bool {
	ls := b.lineStart(b.cursor)
	if ls == 0 {
		return false
	}
	col := b.cursor - ls
	prevEnd := ls - 1
	prevStart := b.lineStart(prevEnd)
	target := prevStart + col
	if target > prevEnd {
		target = prevEnd
	}
	b.cursor = target
	return true
}

// MoveDown moves the cursor to the next logical line, clamping column.
// Returns false if already on the last line.
func (b *TextBuffer) MoveDown() bool {
	le := b.lineEnd(b.cursor)
	if le >= len(b.buf) {
		return false
	}
	ls := b.lineStart(b.cursor)
	col := b.cursor - ls
	nextStart := le + 1
	nextEnd := b.lineEnd(nextStart)
	target := nextStart + col
	if target > nextEnd {
		target = nextEnd
	}
	b.cursor = target
	return true
}

// CursorLocation returns the 0-based logical (row, col) of the cursor.
func (b *TextBuffer) CursorLocation() (row, col int) {
	for i := 0; i < b.cursor && i < len(b.buf); i++ {
		if b.buf[i] == '\n' {
			row++
			col = 0
		} else {
			col++
		}
	}
	return row, col
}

// HandleEditEvent applies standard editing and horizontal navigation events.
// Returns true if the event was consumed.
func (b *TextBuffer) HandleEditEvent(ev InputEvent) bool {
	switch e := ev.(type) {
	case PasteEvent:
		b.InsertText(e.Text)
		return true
	case KeyEvent:
		if e.Rune != 0 && !e.Ctrl && !e.Alt {
			b.InsertText(string(e.Rune))
			return true
		}
		switch e.Key {
		case "ctrl+z":
			b.Undo()
		case "backspace":
			b.Backspace()
		case "delete":
			b.Delete()
		case "ctrl+w", "alt+backspace":
			b.DeleteWordBack()
		case "ctrl+k":
			b.KillToEnd()
		case "ctrl+u":
			b.KillToStart()
		case "left", "ctrl+b":
			b.MoveLeft()
		case "right", "ctrl+f":
			b.MoveRight()
		case "ctrl+left", "alt+left", "alt+b":
			b.MoveWordLeft()
		case "ctrl+right", "alt+right", "alt+f":
			b.MoveWordRight()
		case "home", "ctrl+a":
			b.Home()
		case "end", "ctrl+e":
			b.End()
		default:
			return false
		}
		return true
	}
	return false
}

// VisualLines soft-wraps the buffer into visual rows of at most width columns
// and returns the rows plus the 0-based visual (cursorRow, cursorCol).
func (b *TextBuffer) VisualLines(width int) (lines []string, cursorRow, cursorCol int) {
	if width < 1 {
		width = 1
	}

	lineStart := 0
	for i := 0; i <= len(b.buf); i++ {
		if i < len(b.buf) && b.buf[i] != '\n' {
			continue
		}
		seg := b.buf[lineStart:i]
		cursorInLine := b.cursor >= lineStart && b.cursor <= i
		cursorOffset := b.cursor - lineStart

		wrapped, cRow, cCol := wrapLogicalLine(seg, width, cursorInLine, cursorOffset)
		if cursorInLine {
			cursorRow = len(lines) + cRow
			cursorCol = cCol
		}
		lines = append(lines, wrapped...)
		lineStart = i + 1
	}

	if len(lines) == 0 {
		return []string{""}, 0, 0
	}
	return lines, cursorRow, cursorCol
}

func wrapLogicalLine(seg []rune, width int, hasCursor bool, cursorOff int) (rows []string, cRow, cCol int) {
	if len(seg) == 0 {
		return []string{""}, 0, 0
	}

	var cur strings.Builder
	colW := 0
	placed := false

	for idx, r := range seg {
		disp, w := expandRune(r, colW)
		if colW > 0 && colW+w > width {
			rows = append(rows, cur.String())
			cur.Reset()
			colW = 0
			disp, w = expandRune(r, 0)
		}
		if hasCursor && !placed && idx == cursorOff {
			cRow = len(rows)
			cCol = colW
			placed = true
		}
		cur.WriteString(disp)
		colW += w
	}

	if hasCursor && !placed {
		cRow = len(rows)
		cCol = colW
		if cCol >= width {
			cCol = width - 1
		}
	}
	rows = append(rows, cur.String())
	return rows, cRow, cCol
}

func expandRune(r rune, colOffset int) (string, int) {
	if r == '\t' {
		n := editorTabWidth - (colOffset % editorTabWidth)
		return strings.Repeat(" ", n), n
	}
	if unicode.Is(unicode.Mn, r) || unicode.Is(unicode.Me, r) {
		return string(r), 0
	}
	if isEditorWideRune(r) {
		return string(r), 2
	}
	return string(r), 1
}

func isEditorWideRune(r rune) bool {
	return (r >= 0x1100 && r <= 0x115F) ||
		(r >= 0x2E80 && r <= 0xA4CF) ||
		(r >= 0xAC00 && r <= 0xD7A3) ||
		(r >= 0xF900 && r <= 0xFAFF) ||
		(r >= 0xFE10 && r <= 0xFE19) ||
		(r >= 0xFE30 && r <= 0xFE6F) ||
		(r >= 0xFF00 && r <= 0xFF60) ||
		(r >= 0xFFE0 && r <= 0xFFE6) ||
		(r >= 0x1F300 && r <= 0x1FAFF)
}

func (b *TextBuffer) lineStart(pos int) int {
	for i := pos - 1; i >= 0; i-- {
		if b.buf[i] == '\n' {
			return i + 1
		}
	}
	return 0
}

func (b *TextBuffer) lineEnd(pos int) int {
	for i := pos; i < len(b.buf); i++ {
		if b.buf[i] == '\n' {
			return i
		}
	}
	return len(b.buf)
}

func normalizeNewlines(s string, multiline bool) string {
	s = strings.ReplaceAll(s, "\r\n", "\n")
	s = strings.ReplaceAll(s, "\r", "\n")
	if !multiline {
		s = strings.ReplaceAll(s, "\n", " ")
	}
	return s
}
