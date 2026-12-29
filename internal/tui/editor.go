package tui

import (
	"bufio"
	"io"
	"strings"
	"unicode/utf8"
)

// KeyKind identifies a decoded terminal key event.
type KeyKind int

const (
	KeyRune KeyKind = iota
	KeyEnter
	KeyShiftEnter
	KeyBackspace
	KeyDelete
	KeyTab
	KeyLeft
	KeyRight
	KeyUp
	KeyDown
	KeyHome
	KeyEnd
	KeyCtrlA
	KeyCtrlC
	KeyCtrlD
	KeyCtrlE
	KeyCtrlK
	KeyCtrlU
	KeyCtrlW
	KeyPaste
	KeyUnknown
)

// KeyEvent represents one decoded input event from raw terminal stdin.
type KeyEvent struct {
	Kind KeyKind
	Rune rune
	Text string // populated for KeyPaste
}

// readKey decodes a single KeyEvent from a raw terminal reader.
func readKey(r *bufio.Reader) (KeyEvent, error) {
	b, err := r.ReadByte()
	if err != nil {
		return KeyEvent{}, err
	}
	switch b {
	case 0x01:
		return KeyEvent{Kind: KeyCtrlA}, nil
	case 0x03:
		return KeyEvent{Kind: KeyCtrlC}, nil
	case 0x04:
		return KeyEvent{Kind: KeyCtrlD}, nil
	case 0x05:
		return KeyEvent{Kind: KeyCtrlE}, nil
	case 0x09:
		return KeyEvent{Kind: KeyTab}, nil
	case 0x0b:
		return KeyEvent{Kind: KeyCtrlK}, nil
	case 0x0d, 0x0a:
		return KeyEvent{Kind: KeyEnter}, nil
	case 0x15:
		return KeyEvent{Kind: KeyCtrlU}, nil
	case 0x17:
		return KeyEvent{Kind: KeyCtrlW}, nil
	case 0x7f, 0x08:
		return KeyEvent{Kind: KeyBackspace}, nil
	case 0x1b:
		return readEscape(r)
	default:
		if b < 0x20 {
			return KeyEvent{Kind: KeyUnknown}, nil
		}
		if b < 0x80 {
			return KeyEvent{Kind: KeyRune, Rune: rune(b)}, nil
		}
		// Multi-byte UTF-8 sequence.
		_ = r.UnreadByte()
		ru, _, err := r.ReadRune()
		if err != nil {
			return KeyEvent{}, err
		}
		return KeyEvent{Kind: KeyRune, Rune: ru}, nil
	}
}

func readEscape(r *bufio.Reader) (KeyEvent, error) {
	b, err := r.ReadByte()
	if err != nil {
		return KeyEvent{Kind: KeyUnknown}, err
	}
	switch b {
	case '\r', '\n':
		// Alt+Enter inserts a newline.
		return KeyEvent{Kind: KeyShiftEnter}, nil
	case 'O':
		b2, err := r.ReadByte()
		if err != nil {
			return KeyEvent{Kind: KeyUnknown}, err
		}
		switch b2 {
		case 'H':
			return KeyEvent{Kind: KeyHome}, nil
		case 'F':
			return KeyEvent{Kind: KeyEnd}, nil
		case 'A':
			return KeyEvent{Kind: KeyUp}, nil
		case 'B':
			return KeyEvent{Kind: KeyDown}, nil
		case 'C':
			return KeyEvent{Kind: KeyRight}, nil
		case 'D':
			return KeyEvent{Kind: KeyLeft}, nil
		default:
			return KeyEvent{Kind: KeyUnknown}, nil
		}
	case '[':
		return readCSI(r)
	default:
		return KeyEvent{Kind: KeyUnknown}, nil
	}
}

func readCSI(r *bufio.Reader) (KeyEvent, error) {
	var seq []byte
	for len(seq) < 32 {
		b, err := r.ReadByte()
		if err != nil {
			return KeyEvent{Kind: KeyUnknown}, err
		}
		seq = append(seq, b)
		if (b >= 0x40 && b <= 0x7e) || b == '~' {
			break
		}
	}
	s := string(seq)
	switch s {
	case "A":
		return KeyEvent{Kind: KeyUp}, nil
	case "B":
		return KeyEvent{Kind: KeyDown}, nil
	case "C":
		return KeyEvent{Kind: KeyRight}, nil
	case "D":
		return KeyEvent{Kind: KeyLeft}, nil
	case "H", "1~", "7~":
		return KeyEvent{Kind: KeyHome}, nil
	case "F", "4~", "8~":
		return KeyEvent{Kind: KeyEnd}, nil
	case "3~":
		return KeyEvent{Kind: KeyDelete}, nil
	case "13;2u", "27;2;13~":
		return KeyEvent{Kind: KeyShiftEnter}, nil
	case "200~":
		return readBracketedPaste(r)
	default:
		return KeyEvent{Kind: KeyUnknown}, nil
	}
}

func readBracketedPaste(r *bufio.Reader) (KeyEvent, error) {
	const endSeq = "\x1b[201~"
	var buf strings.Builder
	for {
		b, err := r.ReadByte()
		if err != nil {
			if err == io.EOF {
				return KeyEvent{Kind: KeyPaste, Text: buf.String()}, nil
			}
			return KeyEvent{}, err
		}
		buf.WriteByte(b)
		if strings.HasSuffix(buf.String(), endSeq) {
			text := strings.TrimSuffix(buf.String(), endSeq)
			return KeyEvent{Kind: KeyPaste, Text: text}, nil
		}
	}
}

// EditorAction is returned by Editor.HandleKey to tell the event loop what to do.
type EditorAction int

const (
	ActionNone EditorAction = iota
	ActionSubmit
	ActionCancel
	ActionExit
)

// EditorResult carries the action and any optional payload (submitted text or
// tab completion candidates).
type EditorResult struct {
	Action     EditorAction
	Text       string
	Candidates []string
}

// Editor maintains the interactive input buffer, cursor, command history, and
// slash-command completion state.
type Editor struct {
	buf           []rune
	cursor        int
	history       []string
	historyIdx    int
	savedDraft    string
	slashCommands []string
}

// NewEditor creates an Editor configured with slash commands for Tab completion.
func NewEditor(slashCommands []string) *Editor {
	cmds := make([]string, len(slashCommands))
	copy(cmds, slashCommands)
	return &Editor{
		slashCommands: cmds,
		historyIdx:    -1,
	}
}

// Text returns the current buffer contents.
func (e *Editor) Text() string {
	return string(e.buf)
}

// Cursor returns the current rune cursor offset within Text().
func (e *Editor) Cursor() int {
	return e.cursor
}

// SetText replaces the buffer contents and moves the cursor to the end.
func (e *Editor) SetText(s string) {
	e.buf = []rune(s)
	e.cursor = len(e.buf)
}

// Clear resets the buffer and history navigation index.
func (e *Editor) Clear() {
	e.buf = nil
	e.cursor = 0
	e.historyIdx = -1
	e.savedDraft = ""
}

// AddHistory appends a non-empty entry to history (deduplicating consecutive matches).
func (e *Editor) AddHistory(entry string) {
	trimmed := strings.TrimSpace(entry)
	if trimmed == "" {
		return
	}
	if len(e.history) > 0 && e.history[len(e.history)-1] == entry {
		return
	}
	e.history = append(e.history, entry)
}

// HandleKey applies a single KeyEvent to the editor state.
func (e *Editor) HandleKey(ev KeyEvent) EditorResult {
	switch ev.Kind {
	case KeyRune:
		e.insertRunes([]rune{ev.Rune})
	case KeyPaste:
		normalized := strings.ReplaceAll(ev.Text, "\r\n", "\n")
		normalized = strings.ReplaceAll(normalized, "\r", "\n")
		e.insertRunes([]rune(normalized))
	case KeyShiftEnter:
		e.insertRunes([]rune{'\n'})
	case KeyEnter:
		// Trailing backslash before cursor continues onto a new line.
		if e.cursor > 0 && e.cursor == len(e.buf) && e.buf[e.cursor-1] == '\\' {
			e.buf[e.cursor-1] = '\n'
			return EditorResult{Action: ActionNone}
		}
		text := e.Text()
		e.AddHistory(text)
		e.Clear()
		return EditorResult{Action: ActionSubmit, Text: text}
	case KeyBackspace:
		if e.cursor > 0 {
			e.buf = append(e.buf[:e.cursor-1], e.buf[e.cursor:]...)
			e.cursor--
		}
	case KeyDelete:
		if e.cursor < len(e.buf) {
			e.buf = append(e.buf[:e.cursor], e.buf[e.cursor+1:]...)
		}
	case KeyLeft:
		if e.cursor > 0 {
			e.cursor--
		}
	case KeyRight:
		if e.cursor < len(e.buf) {
			e.cursor++
		}
	case KeyHome, KeyCtrlA:
		e.cursor = e.lineStart(e.cursor)
	case KeyEnd, KeyCtrlE:
		e.cursor = e.lineEnd(e.cursor)
	case KeyCtrlU:
		start := e.lineStart(e.cursor)
		e.buf = append(e.buf[:start], e.buf[e.cursor:]...)
		e.cursor = start
	case KeyCtrlK:
		end := e.lineEnd(e.cursor)
		e.buf = append(e.buf[:e.cursor], e.buf[end:]...)
	case KeyCtrlW:
		e.deleteWordBack()
	case KeyUp:
		e.historyPrev()
	case KeyDown:
		e.historyNext()
	case KeyTab:
		candidates := e.CompleteSlash()
		return EditorResult{Action: ActionNone, Candidates: candidates}
	case KeyCtrlC:
		if len(e.buf) > 0 {
			e.Clear()
		}
		return EditorResult{Action: ActionCancel}
	case KeyCtrlD:
		if len(e.buf) == 0 {
			return EditorResult{Action: ActionExit}
		}
		if e.cursor < len(e.buf) {
			e.buf = append(e.buf[:e.cursor], e.buf[e.cursor+1:]...)
		}
	}
	return EditorResult{Action: ActionNone}
}

// CompleteSlash completes a leading "/" command in the buffer.
// Returns the matching candidate list when multiple commands share a prefix.
func (e *Editor) CompleteSlash() []string {
	text := string(e.buf[:e.cursor])
	if !strings.HasPrefix(text, "/") || strings.ContainsAny(text, " \t\n") {
		return nil
	}
	var matches []string
	for _, cmd := range e.slashCommands {
		if strings.HasPrefix(cmd, text) {
			matches = append(matches, cmd)
		}
	}
	if len(matches) == 0 {
		return nil
	}
	if len(matches) == 1 {
		rest := []rune(matches[0][len(text):])
		e.insertRunes(rest)
		return nil
	}
	prefix := commonPrefix(matches)
	if len(prefix) > len(text) {
		e.insertRunes([]rune(prefix[len(text):]))
	}
	return matches
}

func (e *Editor) insertRunes(rs []rune) {
	if len(rs) == 0 {
		return
	}
	next := make([]rune, 0, len(e.buf)+len(rs))
	next = append(next, e.buf[:e.cursor]...)
	next = append(next, rs...)
	next = append(next, e.buf[e.cursor:]...)
	e.buf = next
	e.cursor += len(rs)
}

func (e *Editor) lineStart(pos int) int {
	for pos > 0 && e.buf[pos-1] != '\n' {
		pos--
	}
	return pos
}

func (e *Editor) lineEnd(pos int) int {
	for pos < len(e.buf) && e.buf[pos] != '\n' {
		pos++
	}
	return pos
}

func (e *Editor) deleteWordBack() {
	end := e.cursor
	for e.cursor > 0 && (e.buf[e.cursor-1] == ' ' || e.buf[e.cursor-1] == '\t') {
		e.cursor--
	}
	for e.cursor > 0 && e.buf[e.cursor-1] != ' ' && e.buf[e.cursor-1] != '\t' && e.buf[e.cursor-1] != '\n' {
		e.cursor--
	}
	e.buf = append(e.buf[:e.cursor], e.buf[end:]...)
}

func (e *Editor) historyPrev() {
	if len(e.history) == 0 {
		return
	}
	if e.historyIdx == -1 {
		e.savedDraft = e.Text()
		e.historyIdx = len(e.history) - 1
	} else if e.historyIdx > 0 {
		e.historyIdx--
	}
	e.SetText(e.history[e.historyIdx])
}

func (e *Editor) historyNext() {
	if e.historyIdx == -1 {
		return
	}
	if e.historyIdx < len(e.history)-1 {
		e.historyIdx++
		e.SetText(e.history[e.historyIdx])
		return
	}
	e.historyIdx = -1
	e.SetText(e.savedDraft)
	e.savedDraft = ""
}

func commonPrefix(ss []string) string {
	if len(ss) == 0 {
		return ""
	}
	prefix := ss[0]
	for _, s := range ss[1:] {
		i := 0
		for i < len(prefix) && i < len(s) && prefix[i] == s[i] {
			i++
		}
		prefix = prefix[:i]
	}
	// Ensure we don't split a UTF-8 rune.
	for len(prefix) > 0 && !utf8.ValidString(prefix) {
		prefix = prefix[:len(prefix)-1]
	}
	return prefix
}
