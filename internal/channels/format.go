package channels

import (
	"fmt"
	"html"
	"regexp"
	"strings"
	"unicode/utf8"

	"github.com/danielwijaya93/quartz/internal/jmap"
)

// NoReplySentinel suppresses outbound email replies when returned by a turn.
const NoReplySentinel = "NO_REPLY"

var (
	replyPrefixRe = regexp.MustCompile(`(?i)^(?:(?:re|fwd|fw)\s*:\s*)+`)
	whitespaceRe  = regexp.MustCompile(`\s+`)
	linkRe        = regexp.MustCompile(`\[([^\]]+)\]\((https?://[^)\s]+|mailto:[^)\s]+)\)`)
	boldRe        = regexp.MustCompile(`\*\*([^*]+)\*\*|__([^_]+)__`)
	strikeRe      = regexp.MustCompile(`~~([^~]+)~~`)
	italicRe      = regexp.MustCompile(`\*([^*\n]+)\*`)
	inlineCodeRe  = regexp.MustCompile("`([^`\n]+)`")
	orderedListRe = regexp.MustCompile(`^\d+\.\s+(.*)$`)
	hrRe          = regexp.MustCompile(`^(?:---+|\*\*\*+|___+)$`)
)

const (
	emailBodyStyle       = "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;font-size:14px;line-height:1.55;color:#1f2328;"
	emailPreStyle        = "background:#f6f8fa;border:1px solid #d0d7de;border-radius:6px;padding:10px 12px;overflow-x:auto;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px;"
	emailCodeStyle       = "background:#f6f8fa;border-radius:4px;padding:1px 4px;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:0.92em;"
	emailPreCodeStyle    = "background:transparent;padding:0;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;"
	emailBlockquoteStyle = "margin:8px 0;padding:4px 12px;border-left:3px solid #d0d7de;color:#57606a;"
	emailTableStyle      = "border-collapse:collapse;margin:10px 0;"
	emailTHStyle         = "border:1px solid #d0d7de;padding:6px 10px;text-align:left;background:#f6f8fa;font-weight:600;"
	emailTDStyle         = "border:1px solid #d0d7de;padding:6px 10px;text-align:left;"
	emailFooterStyle     = "margin-top:16px;padding-top:8px;border-top:1px solid #d0d7de;font-size:12px;color:#57606a;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;"
)

const emailBlockCSS = `:root{color-scheme:light dark;}` +
	`pre{` + emailPreStyle + `}` +
	`code{` + emailCodeStyle + `}` +
	`pre code{background:transparent;padding:0;}` +
	`blockquote{` + emailBlockquoteStyle + `}` +
	`table{` + emailTableStyle + `}` +
	`th,td{border:1px solid #d0d7de;padding:6px 10px;text-align:left;}` +
	`th{background:#f6f8fa;font-weight:600;}` +
	`.diff-add{color:#1a7f37;background:rgba(46,160,67,0.12);}` +
	`.diff-del{color:#cf222e;background:rgba(248,81,73,0.12);}` +
	`.diff-hunk{color:#0969da;}` +
	`@media (prefers-color-scheme: dark){` +
	`body,.quartz-body{background:#0d1117;color:#e6edf3 !important;}` +
	`pre,code,th{background:#161b22 !important;border-color:#30363d !important;color:#e6edf3 !important;}` +
	`pre code{background:transparent !important;}` +
	`td{border-color:#30363d !important;}` +
	`blockquote,.quartz-footer{border-color:#30363d !important;color:#8b949e !important;}` +
	`.diff-add{color:#3fb950 !important;background:rgba(46,160,67,0.18) !important;}` +
	`.diff-del{color:#f85149 !important;background:rgba(248,81,73,0.18) !important;}` +
	`.diff-hunk{color:#58a6ff !important;}` +
	`}`

// IsNoReply returns true when text is empty or equals the NO_REPLY sentinel.
func IsNoReply(text string) bool {
	cleaned := strings.TrimSpace(strings.Trim(strings.TrimSpace(text), "`"))
	return cleaned == "" || cleaned == NoReplySentinel
}

// ExtractEmailAddress extracts a normalized lowercase email address from a header or bare address.
func ExtractEmailAddress(raw string) string {
	return jmap.ExtractEmailAddress(raw)
}

// SanitizeFilename strips control chars, directory components, dot-segments, and caps UTF-8 length.
func SanitizeFilename(filename string) string {
	return jmap.SanitizeFilename(filename)
}

// NormalizeSessionTitle strips repeated reply/forward prefixes and whitespace to build a session title.
func NormalizeSessionTitle(subject string, maxChars int) string {
	if maxChars <= 0 {
		maxChars = 60
	}
	cleaned := replyPrefixRe.ReplaceAllString(strings.TrimSpace(subject), "")
	cleaned = strings.TrimSpace(whitespaceRe.ReplaceAllString(cleaned, " "))
	if cleaned == "" {
		return "Email thread"
	}
	if utf8.RuneCountInString(cleaned) <= maxChars {
		return cleaned
	}
	runes := []rune(cleaned)
	cut := max(maxChars-1, 1)
	return strings.TrimSpace(string(runes[:cut])) + "…"
}

// FormatInboundPrompt builds the user prompt injected into a session for an inbound message.
func FormatInboundPrompt(
	msg jmap.InboundMessage,
	downloadedFiles []string,
	skippedAttachments []string,
	isFirstTurn bool,
) string {
	sender := ExtractEmailAddress(msg.Sender)
	if sender == "" {
		sender = strings.TrimSpace(msg.Sender)
	}
	headerParts := []string{
		"channel:" + msg.Channel,
		"from:" + sender,
	}
	if isFirstTurn && strings.TrimSpace(msg.Subject) != "" {
		escaped := strings.ReplaceAll(strings.TrimSpace(msg.Subject), `"`, `'`)
		headerParts = append(headerParts, fmt.Sprintf(`subject:"%s"`, escaped))
	}
	header := "[" + strings.Join(headerParts, " ") + "]"

	body := strings.TrimSpace(msg.Text)
	if body == "" {
		body = strings.TrimSpace(msg.RawText)
	}
	sections := []string{header}
	if body != "" {
		sections = append(sections, body)
	}
	if len(downloadedFiles) > 0 {
		var b strings.Builder
		b.WriteString("[attachments saved]")
		for _, p := range downloadedFiles {
			b.WriteString("\n- ")
			b.WriteString(p)
		}
		sections = append(sections, b.String())
	}
	if len(skippedAttachments) > 0 {
		var clean []string
		for _, item := range skippedAttachments {
			if s := strings.TrimSpace(item); s != "" {
				clean = append(clean, s)
			}
		}
		if len(clean) > 0 {
			sections = append(sections, "[Note: Attachment(s) skipped: "+strings.Join(clean, "; ")+"]")
		}
	}
	return strings.Join(sections, "\n\n")
}

// FormatBackgroundWakePrompt builds the synthetic user prompt for an idle
// background wake (cron fire or background bash completion). The full notice
// is embedded when known (push path); the scan path passes an empty notice
// and relies on the kernel-event injection in the turn itself.
func FormatBackgroundWakePrompt(notice string, noReplyEnabled bool) string {
	base := "[quartz background wake] A cron job or background bash job in this session finished while you were idle. " +
		"Act on the [cron]/[bash-done] notice injected into your context on this turn (check on the job / run any scheduled instruction) and report the result to the user in your reply."
	if noReplyEnabled {
		base += " If you already reported this exact result in your previous reply, reply with exactly NO_REPLY."
	}
	if strings.TrimSpace(notice) == "" {
		return base
	}
	return base + "\n\nThe full notice is included below as well:\n" + strings.TrimSpace(notice)
}

// RenderMarkdownHTML renders Markdown to clean, escaped HTML with inline + dark-mode styling.
func RenderMarkdownHTML(markdownText, footer string) string {
	bodyHTML := renderMarkdownBody(markdownText)
	footerHTML := ""
	if trimmed := strings.TrimSpace(footer); trimmed != "" {
		footerHTML = fmt.Sprintf(`<div class="quartz-footer" style="%s">%s</div>`, emailFooterStyle, html.EscapeString(trimmed))
	}
	return fmt.Sprintf(
		`<html><head><meta name="color-scheme" content="light dark"><style>%s</style></head><body><div class="quartz-body" style="%s">%s%s</div></body></html>`,
		emailBlockCSS, emailBodyStyle, bodyHTML, footerHTML,
	)
}

func renderInline(raw string) string {
	// Extract inline code spans first so markdown inside backticks is not formatted.
	var codeSpans []string
	placeholder := "\x00CODE%d\x00"
	protected := inlineCodeRe.ReplaceAllStringFunc(raw, func(m string) string {
		inner := m[1 : len(m)-1]
		idx := len(codeSpans)
		codeSpans = append(codeSpans, fmt.Sprintf(`<code style="%s">%s</code>`, emailCodeStyle, html.EscapeString(inner)))
		return fmt.Sprintf(placeholder, idx)
	})

	escaped := html.EscapeString(protected)
	escaped = linkRe.ReplaceAllString(escaped, `<a href="$2">$1</a>`)
	escaped = boldRe.ReplaceAllStringFunc(escaped, func(m string) string {
		if strings.HasPrefix(m, "**") && strings.HasSuffix(m, "**") {
			return "<strong>" + m[2:len(m)-2] + "</strong>"
		}
		if strings.HasPrefix(m, "__") && strings.HasSuffix(m, "__") {
			return "<strong>" + m[2:len(m)-2] + "</strong>"
		}
		return m
	})
	escaped = strikeRe.ReplaceAllString(escaped, "<del>$1</del>")
	escaped = italicRe.ReplaceAllString(escaped, "<em>$1</em>")

	for i, span := range codeSpans {
		escaped = strings.ReplaceAll(escaped, fmt.Sprintf(placeholder, i), span)
	}
	return escaped
}

func colorizeDiff(code string) string {
	lines := strings.Split(code, "\n")
	for i, line := range lines {
		esc := html.EscapeString(line)
		switch {
		case strings.HasPrefix(line, "+") && !strings.HasPrefix(line, "+++"):
			lines[i] = `<span class="diff-add" style="color:#1a7f37;background:rgba(46,160,67,0.12);">` + esc + `</span>`
		case strings.HasPrefix(line, "-") && !strings.HasPrefix(line, "---"):
			lines[i] = `<span class="diff-del" style="color:#cf222e;background:rgba(248,81,73,0.12);">` + esc + `</span>`
		case strings.HasPrefix(line, "@@"):
			lines[i] = `<span class="diff-hunk" style="color:#0969da;">` + esc + `</span>`
		default:
			lines[i] = esc
		}
	}
	return strings.Join(lines, "\n")
}

func splitTableRow(line string) []string {
	trimmed := strings.TrimSpace(line)
	trimmed = strings.TrimPrefix(trimmed, "|")
	trimmed = strings.TrimSuffix(trimmed, "|")
	parts := strings.Split(trimmed, "|")
	for i := range parts {
		parts[i] = strings.TrimSpace(parts[i])
	}
	return parts
}

func isTableSeparator(line string) bool {
	cells := splitTableRow(line)
	if len(cells) == 0 {
		return false
	}
	for _, c := range cells {
		c = strings.TrimSpace(c)
		if c == "" {
			return false
		}
		for _, r := range c {
			if r != '-' && r != ':' {
				return false
			}
		}
		if !strings.Contains(c, "-") {
			return false
		}
	}
	return true
}

func renderMarkdownBody(text string) string {
	text = strings.ReplaceAll(text, "\r\n", "\n")
	text = strings.ReplaceAll(text, "\r", "\n")
	lines := strings.Split(text, "\n")

	var out strings.Builder
	var paraLines []string
	var listTag string
	var bqLines []string

	flushPara := func() {
		if len(paraLines) == 0 {
			return
		}
		rendered := make([]string, len(paraLines))
		for i, l := range paraLines {
			rendered[i] = renderInline(l)
		}
		out.WriteString("<p>")
		out.WriteString(strings.Join(rendered, "<br>\n"))
		out.WriteString("</p>\n")
		paraLines = paraLines[:0]
	}
	flushList := func() {
		if listTag == "" {
			return
		}
		out.WriteString("</")
		out.WriteString(listTag)
		out.WriteString(">\n")
		listTag = ""
	}
	flushBQ := func() {
		if len(bqLines) == 0 {
			return
		}
		out.WriteString(`<blockquote style="`)
		out.WriteString(emailBlockquoteStyle)
		out.WriteString(`">`)
		out.WriteString(renderMarkdownBody(strings.Join(bqLines, "\n")))
		out.WriteString("</blockquote>\n")
		bqLines = bqLines[:0]
	}
	flushAll := func() {
		flushPara()
		flushList()
		flushBQ()
	}

	for i := 0; i < len(lines); i++ {
		line := lines[i]
		trimmed := strings.TrimSpace(line)

		// Fenced code block
		if strings.HasPrefix(trimmed, "```") {
			flushAll()
			lang := strings.TrimSpace(strings.TrimPrefix(trimmed, "```"))
			var codeLines []string
			for i+1 < len(lines) {
				i++
				if strings.HasPrefix(strings.TrimSpace(lines[i]), "```") {
					break
				}
				codeLines = append(codeLines, lines[i])
			}
			codeRaw := strings.Join(codeLines, "\n")
			if codeRaw != "" {
				codeRaw += "\n"
			}
			var codeHTML string
			if strings.EqualFold(lang, "diff") {
				codeHTML = colorizeDiff(codeRaw)
			} else {
				codeHTML = html.EscapeString(codeRaw)
			}
			classAttr := ""
			if lang != "" {
				classAttr = fmt.Sprintf(` class="language-%s"`, html.EscapeString(lang))
			}
			out.WriteString(fmt.Sprintf(`<pre style="%s"><code%s style="%s">%s</code></pre>`+"\n", emailPreStyle, classAttr, emailPreCodeStyle, codeHTML))
			continue
		}

		// Blank line
		if trimmed == "" {
			flushAll()
			continue
		}

		// Blockquote
		if strings.HasPrefix(trimmed, ">") {
			flushPara()
			flushList()
			content := strings.TrimPrefix(trimmed, ">")
			content = strings.TrimPrefix(content, " ")
			bqLines = append(bqLines, content)
			continue
		}
		flushBQ()

		// Table
		if strings.Contains(trimmed, "|") && i+1 < len(lines) && isTableSeparator(lines[i+1]) {
			flushPara()
			flushList()
			headers := splitTableRow(line)
			i++ // skip separator
			out.WriteString(`<div style="overflow-x:auto"><table style="`)
			out.WriteString(emailTableStyle)
			out.WriteString(`"><thead><tr>`)
			for _, h := range headers {
				out.WriteString(fmt.Sprintf(`<th style="%s">%s</th>`, emailTHStyle, renderInline(h)))
			}
			out.WriteString("</tr></thead><tbody>")
			for i+1 < len(lines) && strings.Contains(lines[i+1], "|") && strings.TrimSpace(lines[i+1]) != "" {
				i++
				row := splitTableRow(lines[i])
				out.WriteString("<tr>")
				for _, c := range row {
					out.WriteString(fmt.Sprintf(`<td style="%s">%s</td>`, emailTDStyle, renderInline(c)))
				}
				out.WriteString("</tr>")
			}
			out.WriteString("</tbody></table></div>\n")
			continue
		}

		// Horizontal rule
		if hrRe.MatchString(trimmed) {
			flushAll()
			out.WriteString("<hr>\n")
			continue
		}

		// Heading
		if strings.HasPrefix(trimmed, "#") {
			level := 0
			for level < len(trimmed) && trimmed[level] == '#' {
				level++
			}
			if level >= 1 && level <= 6 && level < len(trimmed) && trimmed[level] == ' ' {
				flushAll()
				content := strings.TrimSpace(trimmed[level+1:])
				out.WriteString(fmt.Sprintf("<h%d>%s</h%d>\n", level, renderInline(content), level))
				continue
			}
		}

		// Unordered list
		if strings.HasPrefix(trimmed, "- ") || strings.HasPrefix(trimmed, "* ") || strings.HasPrefix(trimmed, "+ ") {
			flushPara()
			if listTag != "ul" {
				flushList()
				listTag = "ul"
				out.WriteString("<ul>\n")
			}
			out.WriteString("<li>" + renderInline(trimmed[2:]) + "</li>\n")
			continue
		}

		// Ordered list
		if m := orderedListRe.FindStringSubmatch(trimmed); m != nil {
			flushPara()
			if listTag != "ol" {
				flushList()
				listTag = "ol"
				out.WriteString("<ol>\n")
			}
			out.WriteString("<li>" + renderInline(m[1]) + "</li>\n")
			continue
		}

		flushList()
		paraLines = append(paraLines, line)
	}
	flushAll()
	return out.String()
}
