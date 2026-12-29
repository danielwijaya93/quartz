package tui

import (
	"strings"
)

// MarkdownRenderer incrementally converts markdown text deltas into ANSI-styled
// terminal output suitable for scrollback streaming.
type MarkdownRenderer struct {
	color       bool
	inCodeBlock bool
	lineBuf     strings.Builder
}

// NewMarkdownRenderer constructs a MarkdownRenderer. When color is false, text
// is emitted unmodified without ANSI escape sequences.
func NewMarkdownRenderer(color bool) *MarkdownRenderer {
	return &MarkdownRenderer{color: color}
}

// Write processes a streaming text chunk and returns the ANSI output ready to
// emit immediately. Incomplete trailing lines are buffered until a newline or
// Flush is called.
func (m *MarkdownRenderer) Write(chunk string) string {
	if !m.color {
		return chunk
	}
	var out strings.Builder
	for i := 0; i < len(chunk); i++ {
		ch := chunk[i]
		if ch == '\n' {
			out.WriteString(m.formatLine(m.lineBuf.String()))
			out.WriteByte('\n')
			m.lineBuf.Reset()
		} else {
			m.lineBuf.WriteByte(ch)
		}
	}
	return out.String()
}

// Flush emits any buffered partial line.
func (m *MarkdownRenderer) Flush() string {
	if !m.color || m.lineBuf.Len() == 0 {
		return ""
	}
	out := m.formatLine(m.lineBuf.String())
	m.lineBuf.Reset()
	return out
}

// Reset clears internal state between turns.
func (m *MarkdownRenderer) Reset() {
	m.inCodeBlock = false
	m.lineBuf.Reset()
}

// FormatMarkdown renders a complete markdown string to ANSI.
func FormatMarkdown(text string, color bool) string {
	if !color {
		return text
	}
	r := NewMarkdownRenderer(true)
	return r.Write(text) + r.Flush()
}

func (m *MarkdownRenderer) formatLine(line string) string {
	trimmed := strings.TrimSpace(line)
	if strings.HasPrefix(trimmed, "```") {
		if m.inCodeBlock {
			m.inCodeBlock = false
			return ansiDim + ansiGray + "```" + ansiReset
		}
		m.inCodeBlock = true
		lang := strings.TrimSpace(strings.TrimPrefix(trimmed, "```"))
		if lang != "" {
			return ansiDim + ansiGray + "``` " + lang + ansiReset
		}
		return ansiDim + ansiGray + "```" + ansiReset
	}

	if m.inCodeBlock {
		return ansiCyan + line + ansiReset
	}

	// Headings (#, ##, ###, ...)
	if level, rest, ok := parseHeading(line); ok {
		prefix := strings.Repeat("#", level) + " "
		return ansiBold + ansiBrightB + prefix + formatInline(rest) + ansiReset
	}

	return formatInline(line)
}

func parseHeading(line string) (level int, rest string, ok bool) {
	i := 0
	for i < len(line) && i < 6 && line[i] == '#' {
		i++
	}
	if i == 0 || i >= len(line) || line[i] != ' ' {
		return 0, "", false
	}
	return i, line[i+1:], true
}

// formatInline applies ANSI styling for inline `code` and **bold** spans.
func formatInline(s string) string {
	var out strings.Builder
	i := 0
	for i < len(s) {
		if s[i] == '`' {
			end := strings.IndexByte(s[i+1:], '`')
			if end >= 0 {
				code := s[i+1 : i+1+end]
				out.WriteString(ansiCyan)
				out.WriteString(code)
				out.WriteString(ansiReset)
				i += end + 2
				continue
			}
		}
		if i+1 < len(s) && s[i] == '*' && s[i+1] == '*' {
			end := strings.Index(s[i+2:], "**")
			if end > 0 {
				bold := s[i+2 : i+2+end]
				out.WriteString(ansiBold)
				out.WriteString(bold)
				out.WriteString(ansiReset)
				i += end + 4
				continue
			}
		}
		out.WriteByte(s[i])
		i++
	}
	return out.String()
}
