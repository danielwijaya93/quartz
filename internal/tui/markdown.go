package tui

import (
	"strings"
)

// FormatMarkdown renders a subset of Markdown (headings, bold, italic,
// inline code, fenced code blocks with dim borders, bullet/numbered lists,
// blockquotes, and horizontal rules) into ANSI-styled terminal text wrapped to width.
func FormatMarkdown(src string, width int, pal Palette) string {
	if src == "" {
		return ""
	}
	if width < 10 {
		width = 80
	}
	normalized := strings.ReplaceAll(src, "\r\n", "\n")
	rawLines := strings.Split(normalized, "\n")

	var out []string
	inFence := false
	fenceChar := byte(0)
	fenceCount := 0

	for _, line := range rawLines {
		trimmed := strings.TrimSpace(line)

		// Fenced code block open/close.
		if ch, count, rest, ok := parseFenceMarker(trimmed); ok {
			if !inFence {
				if ch != '`' || !strings.ContainsRune(rest, '`') {
					inFence = true
					fenceChar = ch
					fenceCount = count
					label := strings.TrimSpace(rest)
					header := "┌─"
					if label != "" {
						header += " " + label + " "
					}
					if rem := width - CellWidth(header); rem > 0 {
						header += strings.Repeat("─", rem)
					}
					out = append(out, StyleText(pal.Muted, header))
					continue
				}
			} else if ch == fenceChar && count >= fenceCount && strings.TrimSpace(rest) == "" {
				inFence = false
				fenceChar = 0
				fenceCount = 0
				out = append(out, StyleText(pal.Muted, "└"+strings.Repeat("─", max(1, width-1))))
				continue
			}
		}

		if inFence {
			out = append(out, StyleText(pal.Muted, "│ ")+line)
			continue
		}

		// Horizontal rule (---, ***, ___).
		if isHorizontalRule(trimmed) {
			out = append(out, StyleText(pal.Muted, strings.Repeat("─", width)))
			continue
		}

		// Headings (# .. ######).
		if level, heading, ok := parseHeading(trimmed); ok {
			style := pal.Brand
			switch level {
			case 1:
				style = pal.Brand
			case 2:
				style = pal.Primary
			default:
				style = pal.Accent
			}
			styled := formatInlineMarkdown(heading, pal)
			for _, w := range wrapANSI(styled, width) {
				out = append(out, StyleText(style, w))
			}
			continue
		}

		// Blockquote (> ...).
		if strings.HasPrefix(trimmed, ">") {
			body := strings.TrimPrefix(trimmed, ">")
			body = strings.TrimPrefix(body, " ")
			styled := formatInlineMarkdown(body, pal)
			prefix := StyleText(pal.Muted, "│ ")
			for _, w := range wrapANSI(styled, max(8, width-2)) {
				out = append(out, prefix+w)
			}
			continue
		}

		// Unordered bullet list (- / * / + ).
		if indent, body, ok := parseBullet(line); ok {
			bulletPrefix := indent + StyleText(pal.Accent, "• ")
			contPrefix := indent + "  "
			indentW := len(indent) + 2
			styled := formatInlineMarkdown(body, pal)
			wrapped := wrapANSI(styled, max(8, width-indentW))
			for i, w := range wrapped {
				if i == 0 {
					out = append(out, bulletPrefix+w)
				} else {
					out = append(out, contPrefix+w)
				}
			}
			continue
		}

		// Ordered list (1. ...).
		if indent, marker, body, ok := parseOrderedItem(line); ok {
			firstPrefix := indent + StyleText(pal.Accent, marker+" ")
			contPrefix := indent + strings.Repeat(" ", len(marker)+1)
			indentW := len(indent) + len(marker) + 1
			styled := formatInlineMarkdown(body, pal)
			wrapped := wrapANSI(styled, max(8, width-indentW))
			for i, w := range wrapped {
				if i == 0 {
					out = append(out, firstPrefix+w)
				} else {
					out = append(out, contPrefix+w)
				}
			}
			continue
		}

		if trimmed == "" {
			out = append(out, "")
			continue
		}

		styled := formatInlineMarkdown(line, pal)
		out = append(out, wrapANSI(styled, width)...)
	}

	// Close an unterminated fence cleanly.
	if inFence {
		out = append(out, StyleText(pal.Muted, "└"+strings.Repeat("─", max(1, width-1))))
	}

	return strings.Join(out, "\n")
}

func parseFenceMarker(trimmed string) (ch byte, count int, rest string, ok bool) {
	if len(trimmed) < 3 {
		return 0, 0, "", false
	}
	ch = trimmed[0]
	if ch != '`' && ch != '~' {
		return 0, 0, "", false
	}
	count = 0
	for count < len(trimmed) && trimmed[count] == ch {
		count++
	}
	if count < 3 {
		return 0, 0, "", false
	}
	return ch, count, trimmed[count:], true
}

func isHorizontalRule(trimmed string) bool {
	if len(trimmed) < 3 {
		return false
	}
	var ch rune
	count := 0
	for _, r := range trimmed {
		if r == ' ' || r == '\t' {
			continue
		}
		if r != '-' && r != '*' && r != '_' {
			return false
		}
		if ch == 0 {
			ch = r
		} else if r != ch {
			return false
		}
		count++
	}
	return count >= 3
}

func parseHeading(trimmed string) (level int, text string, ok bool) {
	i := 0
	for i < len(trimmed) && i < 6 && trimmed[i] == '#' {
		i++
	}
	if i == 0 || i >= len(trimmed) || trimmed[i] != ' ' {
		return 0, "", false
	}
	return i, strings.TrimSpace(trimmed[i+1:]), true
}

func parseBullet(line string) (indent, body string, ok bool) {
	trimmed := strings.TrimLeft(line, " \t")
	if len(trimmed) < 2 {
		return "", "", false
	}
	if (trimmed[0] == '-' || trimmed[0] == '*' || trimmed[0] == '+') && trimmed[1] == ' ' {
		indent = line[:len(line)-len(trimmed)]
		return indent, trimmed[2:], true
	}
	return "", "", false
}

func parseOrderedItem(line string) (indent, marker, body string, ok bool) {
	trimmed := strings.TrimLeft(line, " \t")
	i := 0
	for i < len(trimmed) && trimmed[i] >= '0' && trimmed[i] <= '9' {
		i++
	}
	if i == 0 || i+1 >= len(trimmed) {
		return "", "", "", false
	}
	if trimmed[i] == '.' && trimmed[i+1] == ' ' {
		indent = line[:len(line)-len(trimmed)]
		return indent, trimmed[:i+1], trimmed[i+2:], true
	}
	return "", "", "", false
}

// formatInlineMarkdown handles inline code (`...`), bold (**...**), and italic (*...*).
func formatInlineMarkdown(s string, pal Palette) string {
	var b strings.Builder
	i := 0
	n := len(s)
	for i < n {
		// Inline code span.
		if s[i] == '`' {
			end := strings.IndexByte(s[i+1:], '`')
			if end >= 0 {
				code := s[i+1 : i+1+end]
				b.WriteString(StyleText(pal.Accent, code))
				i += end + 2
				continue
			}
		}
		// Bold (**...**).
		if i+1 < n && s[i] == '*' && s[i+1] == '*' {
			end := strings.Index(s[i+2:], "**")
			if end > 0 {
				inner := s[i+2 : i+2+end]
				b.WriteString(StyleText(ansiBold, inner))
				i += end + 4
				continue
			}
		}
		// Italic (*...*).
		if s[i] == '*' {
			end := strings.IndexByte(s[i+1:], '*')
			if end > 0 {
				inner := s[i+1 : i+1+end]
				b.WriteString("\x1b[3m" + inner + ansiReset)
				i += end + 2
				continue
			}
		}
		// Bold (__...__).
		if i+1 < n && s[i] == '_' && s[i+1] == '_' {
			end := strings.Index(s[i+2:], "__")
			if end > 0 {
				inner := s[i+2 : i+2+end]
				b.WriteString(StyleText(ansiBold, inner))
				i += end + 4
				continue
			}
		}
		b.WriteByte(s[i])
		i++
	}
	return b.String()
}

// wrapANSI wraps text containing ANSI escape sequences on word boundaries to width cells,
// preserving leading indentation and active SGR escape state across wrapped lines.
func wrapANSI(s string, width int) []string {
	if width <= 0 || CellWidth(s) <= width {
		return []string{s}
	}
	trimmedLeft := strings.TrimLeft(s, " \t")
	indent := s[:len(s)-len(trimmedLeft)]
	words := strings.Fields(trimmedLeft)
	if len(words) == 0 {
		return []string{""}
	}
	indentW := CellWidth(indent)
	var lines []string
	cur := indent + words[0]
	curW := indentW + CellWidth(words[0])
	activeSGR := updateSGRState("", words[0])

	for _, w := range words[1:] {
		ww := CellWidth(w)
		if curW+1+ww <= width {
			cur += " " + w
			curW += 1 + ww
			activeSGR = updateSGRState(activeSGR, w)
		} else {
			if activeSGR != "" {
				cur += ansiReset
			}
			lines = append(lines, cur)
			cur = indent + activeSGR + w
			curW = indentW + ww
			activeSGR = updateSGRState(activeSGR, w)
		}
	}
	lines = append(lines, cur)
	return lines
}

// updateSGRState tracks the last non-reset CSI SGR sequence active at the end of s.
func updateSGRState(cur, s string) string {
	if !strings.ContainsRune(s, '\x1b') {
		return cur
	}
	for _, m := range ansiEscapeRe.FindAllString(s, -1) {
		if strings.HasPrefix(m, "\x1b[") && strings.HasSuffix(m, "m") {
			if m == "\x1b[0m" || m == "\x1b[m" {
				cur = ""
			} else {
				cur = m
			}
		}
	}
	return cur
}
