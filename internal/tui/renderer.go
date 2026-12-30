package tui

import (
	"fmt"
	"io"
	"strings"
	"sync"
)

const (
	syncBegin  = "\x1b[?2026h"
	syncEnd    = "\x1b[?2026l"
	hideCursor = "\x1b[?25l"
	showCursor = "\x1b[?25h"

	inputPromptPrefix = "› "
	inputPlaceholder  = "Ask anything · /help · @file · !cmd · Ctrl+Shift+P"
	maxCompletionRows = 8
)

// CompletionItem describes one entry in the inline completion popup.
type CompletionItem struct {
	Value   string
	Display string
	Meta    string
}

// CommandOutputWindow tracks the visible slice of a below-dock scrollable command output panel.
type CommandOutputWindow struct {
	TotalLines    int
	ContentBudget int
	ScrollOffset  int
}

// MaxOffset returns the largest valid scroll offset.
func (w CommandOutputWindow) MaxOffset() int {
	if w.TotalLines <= w.ContentBudget {
		return 0
	}
	return w.TotalLines - w.ContentBudget
}

// Scrolled computes the next clamped scroll offset for a navigation key.
func (w CommandOutputWindow) Scrolled(key string) (int, bool) {
	page := w.ContentBudget
	if page <= 0 {
		page = 10
	}
	var target int
	switch key {
	case "up":
		target = w.ScrollOffset - 1
	case "down":
		target = w.ScrollOffset + 1
	case "pageup":
		target = w.ScrollOffset - page
	case "pagedown":
		target = w.ScrollOffset + page
	case "home":
		target = 0
	case "end":
		target = w.MaxOffset()
	default:
		return w.ScrollOffset, false
	}
	if target < 0 {
		target = 0
	}
	if maxOff := w.MaxOffset(); target > maxOff {
		target = maxOff
	}
	return target, true
}

// DockFrameState is the immutable snapshot passed to ComposeDockFrame.
type DockFrameState struct {
	ProgressLine        string
	StatusLine          string
	ModalLines          []string
	CursorInModal       bool
	Completions         []CompletionItem
	SelectedIdx         int
	DividerLabel        string
	InputLines          []string
	CursorRow           int
	CursorCol           int
	Banner              BannerState
	TurnRunning         bool
	QueuedCount         int
	SubmitMode          string
	Aborting            bool
	CommandOutputLines  []string
	CommandOutputScroll int
	MaxHeight           int
}

// DockFrame holds rendered ANSI lines and hardware cursor coordinates for one frame.
type DockFrame struct {
	Lines               []string
	CursorRow           int
	CursorCol           int
	Width               int
	EditorTop           int
	EditorRows          int
	CommandOutputWindow *CommandOutputWindow
}

// FormatDivider renders a full-width horizontal rule with optional right-aligned label.
func FormatDivider(width int, label string, pal Palette) string {
	if width < 1 {
		width = 1
	}
	label = strings.TrimSpace(label)
	if label == "" {
		return StyleText(pal.Muted, strings.Repeat("─", width))
	}
	hint := " " + label
	hintW := CellWidth(hint)
	if hintW >= width {
		return StyleText(pal.Muted, ClipCells(hint, width))
	}
	return StyleText(pal.Muted, strings.Repeat("─", width-hintW)+hint)
}

func formatCompletionLines(items []CompletionItem, selected int, width int, pal Palette) []string {
	if len(items) == 0 {
		return nil
	}
	if width < 1 {
		width = 1
	}
	visible := maxCompletionRows
	if len(items) < visible {
		visible = len(items)
	}
	start := 0
	if selected >= 0 {
		half := visible / 2
		start = selected - half
		if start < 0 {
			start = 0
		}
		if maxStart := len(items) - visible; start > maxStart {
			start = maxStart
		}
	}
	end := start + visible
	out := make([]string, 0, visible+1)

	for i := start; i < end; i++ {
		item := items[i]
		label := item.Display
		if label == "" {
			label = item.Value
		}
		isSel := i == selected
		prefix := "  " + label
		prefixW := CellWidth(prefix)

		var line string
		if item.Meta != "" && width-prefixW-2 > 3 {
			room := width - prefixW - 2
			meta := item.Meta
			if CellWidth(meta) > room {
				meta = ClipCells(meta, room-1) + "…"
			}
			linePlain := prefix + "  " + meta
			if isSel {
				if w := CellWidth(linePlain); w < width {
					linePlain += strings.Repeat(" ", width-w)
				}
				line = StyleText(pal.Inverse+pal.Accent, linePlain)
			} else {
				line = prefix + StyleText(pal.Muted, "  "+meta)
			}
		} else {
			if prefixW > width {
				prefix = ClipCells(prefix, max(0, width-1)) + "…"
				prefixW = CellWidth(prefix)
			}
			if isSel {
				if prefixW < width {
					prefix += strings.Repeat(" ", width-prefixW)
				}
				line = StyleText(pal.Inverse+pal.Accent, prefix)
			} else {
				line = prefix
			}
		}
		out = append(out, line)
	}
	if end < len(items) {
		out = append(out, StyleText(pal.Muted, fmt.Sprintf("   ↓ %d more", len(items)-end)))
	}
	return out
}

func resolveDividerLabel(state DockFrameState) string {
	var parts []string
	if state.DividerLabel != "" {
		parts = append(parts, state.DividerLabel)
	}
	if state.Aborting {
		parts = append(parts, "Aborting...")
	} else if state.QueuedCount > 0 {
		parts = append(parts, fmt.Sprintf("%d queued", state.QueuedCount))
	} else if state.TurnRunning && state.DividerLabel == "" {
		parts = append(parts, "working")
	}
	if state.SubmitMode == "queue" {
		parts = append(parts, "Enter: queue (Ctrl+Q)")
	}
	return strings.Join(parts, bannerSep)
}

// ComposeDockFrame builds the complete bottom-dock frame lines and cursor location.
func ComposeDockFrame(state DockFrameState, width int, pal Palette) DockFrame {
	if width < 1 {
		width = 1
	}
	lines := make([]string, 0, 8+len(state.InputLines)+len(state.ModalLines))

	// Optional live progress or transient status line above the dock.
	if state.ProgressLine != "" {
		lines = append(lines, strings.Split(state.ProgressLine, "\n")...)
	} else if state.StatusLine != "" {
		lines = append(lines, state.StatusLine)
	}

	// Optional inline modal overlay lines.
	modalTop := len(lines)
	if len(state.ModalLines) > 0 {
		lines = append(lines, state.ModalLines...)
	}

	// Top horizontal divider with optional state label.
	lines = append(lines, FormatDivider(width, resolveDividerLabel(state), pal))

	// Multi-line input box.
	editorTop := len(lines)
	inputLines := state.InputLines
	isEmpty := len(inputLines) == 0 || (len(inputLines) == 1 && inputLines[0] == "")
	prefixW := CellWidth(inputPromptPrefix)

	if isEmpty {
		ph := inputPlaceholder
		if room := width - prefixW; room >= 0 && CellWidth(ph) > room {
			ph = ClipCells(ph, room)
		}
		lines = append(lines, StyleText(pal.Accent, inputPromptPrefix)+StyleText(pal.Muted, ph))
	} else {
		for idx, raw := range inputLines {
			prefix := "  "
			if idx == 0 {
				prefix = StyleText(pal.Accent, inputPromptPrefix)
			}
			lines = append(lines, prefix+raw)
		}
	}
	editorRows := len(lines) - editorTop

	var cursorRow, cursorCol int
	if state.CursorInModal && len(state.ModalLines) > 0 {
		mRow := state.CursorRow
		if mRow < 0 {
			mRow = 0
		}
		if mRow >= len(state.ModalLines) {
			mRow = len(state.ModalLines) - 1
		}
		mCol := state.CursorCol
		if mCol < 0 {
			mCol = 0
		}
		cursorRow = modalTop + mRow
		cursorCol = mCol
	} else {
		cRow := state.CursorRow
		if cRow < 0 {
			cRow = 0
		}
		if cRow >= editorRows {
			cRow = editorRows - 1
		}
		cCol := state.CursorCol
		if cCol < 0 {
			cCol = 0
		}
		cursorRow = editorTop + cRow
		cursorCol = prefixW + cCol
	}

	// Optional completion popup (up to 8 rows), below input lines and above bottom divider.
	if len(state.Completions) > 0 {
		lines = append(lines, formatCompletionLines(state.Completions, state.SelectedIdx, width, pal)...)
	}

	// Bottom horizontal divider.
	lines = append(lines, FormatDivider(width, "", pal))

	// 1-line pinned bottom banner.
	lines = append(lines, FormatBanner(state.Banner, width, pal))

	// Optional below-dock scrollable & Esc-dismissable command output panel
	// (used for /helpers, /prompt, /help, /usage, /status, /diff, /todo, etc.).
	var cmdWin *CommandOutputWindow
	if len(state.CommandOutputLines) > 0 {
		wrapped := wrapCommandOutputLines(state.CommandOutputLines, width)
		maxH := state.MaxHeight
		if maxH <= 0 {
			maxH = 24
		}
		// Reserve space for the dock lines above plus 1 footer line.
		avail := maxH - len(lines) - 1
		if avail < 3 {
			avail = 3
		}
		if avail > 20 {
			avail = 20
		}
		total := len(wrapped)
		contentBudget := avail
		maxOff := 0
		if total > contentBudget {
			maxOff = total - contentBudget
		}
		clamped := state.CommandOutputScroll
		if clamped < 0 {
			clamped = 0
		}
		if clamped > maxOff {
			clamped = maxOff
		}
		end := clamped + contentBudget
		if end > total {
			end = total
		}
		lines = append(lines, wrapped[clamped:end]...)
		var footerText string
		if total > contentBudget {
			footerText = fmt.Sprintf("↑/↓ scroll · PgUp/PgDn · lines %d–%d/%d · Esc to dismiss", clamped+1, end, total)
		} else {
			footerText = "Esc to dismiss"
		}
		lines = append(lines, StyleText(pal.Muted, ClipCells(footerText, width)))
		cmdWin = &CommandOutputWindow{
			TotalLines:    total,
			ContentBudget: contentBudget,
			ScrollOffset:  clamped,
		}
	}

	return DockFrame{
		Lines:               lines,
		CursorRow:           cursorRow,
		CursorCol:           cursorCol,
		Width:               width,
		EditorTop:           editorTop,
		EditorRows:          editorRows,
		CommandOutputWindow: cmdWin,
	}
}

func wrapCommandOutputLines(rawLines []string, width int) []string {
	if width < 10 {
		width = 10
	}
	out := make([]string, 0, len(rawLines))
	for _, raw := range rawLines {
		// Split embedded newlines first.
		for _, part := range strings.Split(strings.ReplaceAll(raw, "\r\n", "\n"), "\n") {
			if CellWidth(part) <= width {
				out = append(out, part)
				continue
			}
			// Soft-wrap long lines to width so the below-dock panel never wraps unpredictably.
			rem := part
			for CellWidth(rem) > width {
				head, tail, clipped := splitANSICells(rem, width)
				if !clipped || head == "" || len(tail) == len(rem) {
					break
				}
				out = append(out, head)
				rem = tail
			}
			if rem != "" {
				out = append(out, rem)
			}
		}
	}
	for len(out) > 0 && strings.TrimSpace(out[len(out)-1]) == "" {
		out = out[:len(out)-1]
	}
	return out
}

// InlineRenderer owns the bottom inline terminal region and real scrollback emission above it.
type InlineRenderer struct {
	mu            sync.Mutex
	w             io.Writer
	dockLines     []string
	cursorRow     int
	cursorCol     int
	cursorVisible bool
	width         int
	lastFrame     DockFrame
	hasFrame      bool
}

// NewInlineRenderer creates a synchronized inline dock renderer writing to w.
func NewInlineRenderer(w io.Writer) *InlineRenderer {
	return &InlineRenderer{
		w:             w,
		cursorVisible: true,
	}
}

// PaintedHeight returns the number of terminal rows currently occupied by the dock.
func (r *InlineRenderer) PaintedHeight() int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return len(r.dockLines)
}

// CursorRow returns the renderer's tracked hardware cursor row inside the dock.
func (r *InlineRenderer) CursorRow() int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.cursorRow
}

func (r *InlineRenderer) moveToTopLocked() string {
	if r.cursorRow > 0 {
		return fmt.Sprintf("\r\x1b[%dA", r.cursorRow)
	}
	return "\r"
}

func (r *InlineRenderer) paintLinesLocked(buf *strings.Builder, frame DockFrame) {
	newLines := frame.Lines
	prevLines := r.dockLines
	fullRedraw := len(prevLines) == 0 || r.width != frame.Width || len(newLines) != len(prevLines)

	if fullRedraw {
		if r.width > 0 && r.width != frame.Width {
			// Clear stale wrapped rows left behind when terminal width changes (especially shrinks).
			buf.WriteString("\r\x1b[J")
		}
		for idx, line := range newLines {
			if idx > 0 {
				buf.WriteString("\r\n")
			}
			buf.WriteString("\r\x1b[2K")
			buf.WriteString(line)
		}
		buf.WriteString("\x1b[J")
		r.cursorRow = max(0, len(newLines)-1)
	} else {
		cur := 0
		for idx := range newLines {
			if newLines[idx] == prevLines[idx] {
				continue
			}
			if idx > cur {
				buf.WriteString(fmt.Sprintf("\x1b[%dB", idx-cur))
			}
			buf.WriteString("\r\x1b[2K")
			buf.WriteString(newLines[idx])
			cur = idx
		}
		r.cursorRow = cur
	}

	copied := make([]string, len(newLines))
	copy(copied, newLines)
	r.dockLines = copied
	r.width = frame.Width
	r.lastFrame = DockFrame{
		Lines:      copied,
		CursorRow:  frame.CursorRow,
		CursorCol:  frame.CursorCol,
		Width:      frame.Width,
		EditorTop:  frame.EditorTop,
		EditorRows: frame.EditorRows,
	}
	r.hasFrame = true

	// Position hardware cursor inside the input box.
	if len(newLines) == 0 {
		r.cursorRow = 0
		r.cursorCol = 0
		r.cursorVisible = true
		buf.WriteString(showCursor)
		return
	}
	targetRow := frame.CursorRow
	if targetRow < 0 {
		targetRow = 0
	}
	if targetRow >= len(newLines) {
		targetRow = len(newLines) - 1
	}
	targetCol := frame.CursorCol
	if targetCol < 0 {
		targetCol = 0
	}
	delta := targetRow - r.cursorRow
	if delta < 0 {
		buf.WriteString(fmt.Sprintf("\x1b[%dA", -delta))
	} else if delta > 0 {
		buf.WriteString(fmt.Sprintf("\x1b[%dB", delta))
	}
	if targetCol > 0 {
		buf.WriteString(fmt.Sprintf("\r\x1b[%dC", targetCol))
	} else {
		buf.WriteByte('\r')
	}
	buf.WriteString(showCursor)
	r.cursorRow = targetRow
	r.cursorCol = targetCol
	r.cursorVisible = true
}

// EraseDock moves the cursor to the top of the dock and clears to the bottom of the screen.
func (r *InlineRenderer) EraseDock() {
	r.mu.Lock()
	defer r.mu.Unlock()
	if len(r.dockLines) == 0 {
		return
	}
	var buf strings.Builder
	buf.WriteString(syncBegin)
	buf.WriteString(hideCursor)
	buf.WriteString(r.moveToTopLocked())
	buf.WriteString("\x1b[J")
	buf.WriteString(showCursor)
	buf.WriteString(syncEnd)
	r.dockLines = nil
	r.cursorRow = 0
	r.cursorCol = 0
	r.cursorVisible = true
	_, _ = io.WriteString(r.w, buf.String())
}

// EmitScrollback atomically erases the dock, writes ansiText into native scrollback,
// and repaints the last dock frame directly below it.
func (r *InlineRenderer) EmitScrollback(ansiText string) {
	if ansiText == "" {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()

	var buf strings.Builder
	buf.WriteString(syncBegin)
	buf.WriteString(hideCursor)
	if len(r.dockLines) > 0 {
		buf.WriteString(r.moveToTopLocked())
		buf.WriteString("\x1b[J")
		r.dockLines = nil
		r.cursorRow = 0
		r.cursorCol = 0
	}
	buf.WriteString(ansiText)
	if !strings.HasSuffix(ansiText, "\n") {
		buf.WriteByte('\n')
	}
	if r.hasFrame {
		r.paintLinesLocked(&buf, r.lastFrame)
	} else {
		buf.WriteString(showCursor)
		r.cursorVisible = true
	}
	buf.WriteString(syncEnd)
	_, _ = io.WriteString(r.w, buf.String())
}

// PaintDock repaints the bottom dock in-place and parks the hardware cursor
// at (frame.CursorRow, frame.CursorCol).
func (r *InlineRenderer) PaintDock(frame DockFrame) {
	r.mu.Lock()
	defer r.mu.Unlock()

	var buf strings.Builder
	buf.WriteString(syncBegin)
	buf.WriteString(hideCursor)
	if len(r.dockLines) > 0 {
		buf.WriteString(r.moveToTopLocked())
	}
	r.paintLinesLocked(&buf, frame)
	buf.WriteString(syncEnd)
	_, _ = io.WriteString(r.w, buf.String())
}

// Clear erases the dock region and forgets the last painted frame (for clean exit).
func (r *InlineRenderer) Clear() {
	r.mu.Lock()
	defer r.mu.Unlock()

	var buf strings.Builder
	buf.WriteString(showCursor)
	if len(r.dockLines) > 0 {
		buf.WriteString(r.moveToTopLocked())
		buf.WriteString("\x1b[J")
	}
	r.dockLines = nil
	r.hasFrame = false
	r.lastFrame = DockFrame{}
	r.cursorRow = 0
	r.cursorCol = 0
	r.cursorVisible = true
	_, _ = io.WriteString(r.w, buf.String())
}
