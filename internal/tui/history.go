package tui

import (
	"bufio"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// HistoryNavigator manages persistent input history compatible with Quartz's
// ~/.quartz/history (prompt_toolkit FileHistory format: `# timestamp` headers
// with `+`-prefixed entry lines), plus draft preservation across Up/Down.
type HistoryNavigator struct {
	path    string
	entries []string // newest-first
	loaded  bool
	index   int // -1 = draft, 0 = newest, ...
	draft   string
}

// NewHistoryNavigator creates a HistoryNavigator backed by path.
func NewHistoryNavigator(path string) *HistoryNavigator {
	return &HistoryNavigator{
		path:  path,
		index: -1,
	}
}

// DefaultHistoryPath returns ~/.quartz/history if the home directory can be resolved.
func DefaultHistoryPath() string {
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	return filepath.Join(home, ".quartz", "history")
}

// Load reads history entries from disk (newest-first). A missing file is not an error.
func (h *HistoryNavigator) Load() error {
	if h.loaded {
		return nil
	}
	h.loaded = true
	if h.path == "" {
		return nil
	}
	f, err := os.Open(h.path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return err
	}
	defer f.Close()

	var chron []string
	var curLines []string
	flush := func() {
		if len(curLines) > 0 {
			chron = append(chron, strings.Join(curLines, "\n"))
			curLines = nil
		}
	}

	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for sc.Scan() {
		line := sc.Text()
		if strings.HasPrefix(line, "+") {
			curLines = append(curLines, line[1:])
		} else {
			flush()
		}
	}
	flush()
	if err := sc.Err(); err != nil {
		return err
	}

	h.entries = make([]string, len(chron))
	for i := range chron {
		h.entries[i] = chron[len(chron)-1-i]
	}
	return nil
}

// Append writes text to the history file and prepends it to the in-memory list.
func (h *HistoryNavigator) Append(text string) error {
	if text == "" {
		return nil
	}
	_ = h.Load()
	h.entries = append([]string{text}, h.entries...)
	h.Reset()

	if h.path == "" {
		return nil
	}
	if err := os.MkdirAll(filepath.Dir(h.path), 0o755); err != nil {
		return err
	}
	f, err := os.OpenFile(h.path, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		return err
	}
	defer f.Close()

	var b strings.Builder
	fmt.Fprintf(&b, "\n# %s\n", time.Now().Format("2006-01-02 15:04:05.000000"))
	for _, line := range strings.Split(text, "\n") {
		b.WriteByte('+')
		b.WriteString(line)
		b.WriteByte('\n')
	}
	_, err = f.WriteString(b.String())
	return err
}

// Active reports whether the navigator is currently positioned on a history entry
// rather than the unsent draft.
func (h *HistoryNavigator) Active() bool {
	return h.index >= 0
}

// Prev moves one step back into older history. When leaving the draft, draft
// is saved so Next can restore it cleanly.
func (h *HistoryNavigator) Prev(draft string) (string, bool) {
	_ = h.Load()
	if len(h.entries) == 0 {
		return "", false
	}
	if h.index < 0 {
		h.draft = draft
	}
	nextIdx := h.index + 1
	if nextIdx >= len(h.entries) {
		nextIdx = len(h.entries) - 1
	}
	if nextIdx == h.index {
		return "", false
	}
	h.index = nextIdx
	return h.entries[nextIdx], true
}

// Next moves one step forward toward newer history, restoring the saved draft
// when stepping past index 0.
func (h *HistoryNavigator) Next() (string, bool) {
	if h.index < 0 {
		return "", false
	}
	_ = h.Load()
	h.index--
	if h.index < 0 {
		return h.draft, true
	}
	if h.index >= len(h.entries) {
		h.index = len(h.entries) - 1
	}
	return h.entries[h.index], true
}

// Reset returns the cursor to the draft state.
func (h *HistoryNavigator) Reset() {
	h.index = -1
	h.draft = ""
}

// Entries returns a copy of the loaded entries in newest-first order.
func (h *HistoryNavigator) Entries() []string {
	_ = h.Load()
	out := make([]string, len(h.entries))
	copy(out, h.entries)
	return out
}
