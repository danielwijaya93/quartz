package tui

import (
	"fmt"
	"strings"
)

const (
	pickerLabelMinWidth  = 22
	pickerDefaultMaxRows = 12
)

// PickerOption represents one selectable item in an inline PickerModal.
type PickerOption struct {
	ID     string
	Label  string
	Detail string
}

// PickerModal is a flat, borderless, filter-as-you-type inline picker overlay
// used for /model, /theme, /sessions, /effort, and the Ctrl+P Command Palette.
type PickerModal struct {
	Title       string
	options     []PickerOption
	currentID   string
	filter      *TextBuffer
	matches     []PickerOption
	cursor      int
	maxVisible  int
	allowCustom bool
	hint        string
	done        bool
	cancelled   bool
	selected    *PickerOption
}

// NewPickerModal constructs a PickerModal pre-positioned on currentID (if found).
func NewPickerModal(title string, options []PickerOption, currentID string) *PickerModal {
	cp := make([]PickerOption, len(options))
	copy(cp, options)
	m := &PickerModal{
		Title:      title,
		options:    cp,
		currentID:  currentID,
		filter:     NewSingleLineTextBuffer(),
		maxVisible: pickerDefaultMaxRows,
		hint:       "Keyboard: ↑/↓ Navigate  enter Select  esc Cancel",
	}
	m.refilter()
	return m
}

// SetHint overrides the footer keyboard hint.
func (m *PickerModal) SetHint(hint string) {
	m.hint = hint
}

// SetAllowCustom allows submitting the typed query when no option matches.
func (m *PickerModal) SetAllowCustom(allow bool) {
	m.allowCustom = allow
}

// SetMaxVisible sets the maximum number of visible rows in the scrolling window.
func (m *PickerModal) SetMaxVisible(n int) {
	if n > 0 {
		m.maxVisible = n
	}
}

// Done reports whether the user confirmed or cancelled the modal.
func (m *PickerModal) Done() bool {
	return m.done
}

// Cancelled reports whether the modal was dismissed with Esc or Ctrl+C.
func (m *PickerModal) Cancelled() bool {
	return m.cancelled
}

// Selected returns the confirmed option, or nil if still open or cancelled.
func (m *PickerModal) Selected() *PickerOption {
	if m.selected == nil {
		return nil
	}
	cp := *m.selected
	return &cp
}

// Active returns the currently highlighted option while browsing (useful for live previews).
func (m *PickerModal) Active() *PickerOption {
	if len(m.matches) == 0 || m.cursor < 0 || m.cursor >= len(m.matches) {
		return nil
	}
	cp := m.matches[m.cursor]
	return &cp
}

// Filter returns the current search query string.
func (m *PickerModal) Filter() string {
	return m.filter.Text()
}

// Matches returns a copy of the currently filtered options.
func (m *PickerModal) Matches() []PickerOption {
	out := make([]PickerOption, len(m.matches))
	copy(out, m.matches)
	return out
}

func (m *PickerModal) refilter() {
	needle := strings.ToLower(strings.TrimSpace(m.filter.Text()))
	if needle == "" {
		m.matches = make([]PickerOption, len(m.options))
		copy(m.matches, m.options)
	} else {
		m.matches = nil
		for _, opt := range m.options {
			if strings.Contains(strings.ToLower(opt.Label), needle) ||
				strings.Contains(strings.ToLower(opt.ID), needle) ||
				strings.Contains(strings.ToLower(opt.Detail), needle) {
				m.matches = append(m.matches, opt)
			}
		}
	}
	m.cursor = 0
	if needle == "" && m.currentID != "" {
		for i, opt := range m.matches {
			if opt.ID == m.currentID {
				m.cursor = i
				break
			}
		}
	}
}

// HandleEvent processes a decoded terminal InputEvent.
func (m *PickerModal) HandleEvent(ev InputEvent) bool {
	if m.done {
		return false
	}
	if ke, ok := ev.(KeyEvent); ok {
		switch ke.Key {
		case "escape", "ctrl+c":
			m.done = true
			m.cancelled = true
			m.selected = nil
			return true
		case "enter":
			m.accept()
			return true
		case "up", "ctrl+p":
			if len(m.matches) > 0 {
				m.cursor = (m.cursor - 1 + len(m.matches)) % len(m.matches)
			}
			return true
		case "down", "ctrl+n":
			if len(m.matches) > 0 {
				m.cursor = (m.cursor + 1) % len(m.matches)
			}
			return true
		case "pageup":
			if len(m.matches) > 0 {
				m.cursor -= m.maxVisible
				if m.cursor < 0 {
					m.cursor = 0
				}
			}
			return true
		case "pagedown":
			if len(m.matches) > 0 {
				m.cursor += m.maxVisible
				if m.cursor >= len(m.matches) {
					m.cursor = len(m.matches) - 1
				}
			}
			return true
		}
	}

	if m.filter.HandleEditEvent(ev) {
		m.refilter()
		return true
	}
	return false
}

func (m *PickerModal) accept() {
	if len(m.matches) > 0 {
		opt := m.matches[m.cursor]
		m.selected = &opt
		m.done = true
		return
	}
	query := strings.TrimSpace(m.filter.Text())
	if m.allowCustom && query != "" {
		opt := PickerOption{ID: query, Label: query}
		m.selected = &opt
		m.done = true
		return
	}
	m.done = true
	m.cancelled = true
	m.selected = nil
}

// Render formats the modal as flat borderless inline lines for the dock overlay.
func (m *PickerModal) Render(width int) []string {
	lines, _, _ := m.RenderWithCursor(width)
	return lines
}

// RenderWithCursor formats the modal and returns the 0-based cursor row/col inside it.
func (m *PickerModal) RenderWithCursor(width int) (lines []string, cursorRow, cursorCol int) {
	if width < 20 {
		width = 20
	}
	rule := "\x1b[2m" + strings.Repeat("─", width) + "\x1b[0m"
	titleLine := "  \x1b[1m" + m.Title + "\x1b[0m"

	searchPrefix := "Search: "
	filterText := m.filter.Text()
	searchLine := "  \x1b[2m" + searchPrefix + "\x1b[0m" + filterText
	cursorRow = 3
	cursorCol = 2 + len(searchPrefix) + m.filter.Cursor()

	lines = append(lines, rule, titleLine, "", searchLine, "")

	if len(m.matches) == 0 {
		lines = append(lines, "    \x1b[2mNo matching options.\x1b[0m")
	} else {
		total := len(m.matches)
		window := m.maxVisible
		if window > total {
			window = total
		}
		start := m.cursor - window/2
		if start < 0 {
			start = 0
		}
		if start > total-window {
			start = total - window
		}
		end := start + window

		hasDetails := false
		labelW := 0
		for _, opt := range m.matches {
			if opt.Detail != "" {
				hasDetails = true
			}
			if cw := CellWidth(opt.Label); cw > labelW {
				labelW = cw
			}
		}
		if hasDetails && labelW+3 < pickerLabelMinWidth {
			labelW = pickerLabelMinWidth
		} else if hasDetails {
			labelW += 3
		}

		for i := start; i < end; i++ {
			opt := m.matches[i]
			sel := i == m.cursor
			prefix := "  "
			if sel {
				prefix = "> "
			}
			labelCol := opt.Label
			if hasDetails {
				if pad := labelW - CellWidth(opt.Label); pad > 0 {
					labelCol = opt.Label + strings.Repeat(" ", pad)
				}
			}
			var row strings.Builder
			row.WriteString("  ")
			if sel {
				row.WriteString("\x1b[1;36m")
				row.WriteString(prefix)
				row.WriteString(labelCol)
				row.WriteString("\x1b[0m")
			} else {
				row.WriteString(prefix)
				row.WriteString(labelCol)
			}
			if opt.Detail != "" {
				row.WriteString("\x1b[2m")
				row.WriteString(opt.Detail)
				row.WriteString("\x1b[0m")
			}
			lines = append(lines, ClipCells(row.String(), width))
		}
		if end < total {
			lines = append(lines, fmt.Sprintf("    \x1b[2m↓ %d more\x1b[0m", total-end))
		}
	}

	hint := m.hint
	if len(m.matches) == 0 {
		q := strings.TrimSpace(filterText)
		if m.allowCustom && q != "" {
			hint = fmt.Sprintf("Keyboard: enter Use '%s'  esc Cancel", q)
		} else {
			hint = "No matching options · esc Cancel"
		}
	}
	if hint != "" {
		lines = append(lines, "", "  \x1b[2m"+hint+"\x1b[0m")
	}
	return lines, cursorRow, cursorCol
}
