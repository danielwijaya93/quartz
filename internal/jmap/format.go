package jmap

import (
	"html"
	"net/mail"
	"path/filepath"
	"regexp"
	"strings"
	"unicode/utf8"
)

const maxFilenameBytes = 255

var (
	controlCharsRe    = regexp.MustCompile(`[\x00-\x1f\x7f]+`)
	origMsgRe         = regexp.MustCompile(`(?i)^\s*-{2,}\s*Original Message\s*-{2,}\s*$`)
	outlookRuleRe     = regexp.MustCompile(`^\s*_{10,}\s*$`)
	outlookHeaderRe   = regexp.MustCompile(`(?i)^\s*(?:From|Sent|To|Cc|Date|Subject):\s+\S`)
	outlookFromRe     = regexp.MustCompile(`(?i)^\s*From:\s+\S`)
	signatureDelimRe  = regexp.MustCompile(`^\s*(?:--|—)\s*$`)
	mobileFooterRe    = regexp.MustCompile(`(?i)^\s*(?:sent from my |get outlook for |sent (?:using|with) )`)
	attributionRe     = regexp.MustCompile(`(?i)^\s*On\b.+\bwrote:\s*$`)
	attributionStartR = regexp.MustCompile(`(?i)^\s*On\b`)
	wroteEndRe        = regexp.MustCompile(`(?i)\bwrote:\s*$`)

	htmlSkipTags = map[string]bool{
		"script": true,
		"style":  true,
	}
	htmlBlockTags = map[string]bool{
		"br": true, "p": true, "div": true, "li": true,
		"h1": true, "h2": true, "h3": true, "h4": true, "h5": true, "h6": true,
		"tr": true, "td": true, "th": true, "blockquote": true, "pre": true, "hr": true,
	}
)

const (
	maxAttributionLines    = 3
	maxAttributionChars    = 300
	maxTrailingSigLines    = 8
)

// ExtractEmailAddress extracts a normalized lowercase email address from a header or bare address.
func ExtractEmailAddress(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return ""
	}
	if addr, err := mail.ParseAddress(trimmed); err == nil && strings.TrimSpace(addr.Address) != "" {
		return strings.ToLower(strings.TrimSpace(addr.Address))
	}
	return strings.ToLower(trimmed)
}

// SanitizeFilename strips control characters, directory components, dot-segments,
// and caps UTF-8 byte length at 255 bytes.
func SanitizeFilename(filename string) string {
	cleaned := controlCharsRe.ReplaceAllString(filename, "")
	cleaned = strings.ReplaceAll(cleaned, `\`, "/")
	parts := strings.Split(cleaned, "/")
	candidate := strings.TrimSpace(parts[len(parts)-1])
	if candidate == "" || candidate == "." || candidate == ".." {
		return "attachment"
	}
	candidate = truncateUTF8Filename(candidate, maxFilenameBytes)
	if candidate == "" || candidate == "." || candidate == ".." {
		return "attachment"
	}
	return candidate
}

func truncateUTF8Filename(name string, maxBytes int) string {
	if len(name) <= maxBytes {
		return name
	}
	suffix := filepath.Ext(name)
	stem := name
	budget := maxBytes
	if suffix != "" && len(suffix) < maxBytes {
		stem = name[:len(name)-len(suffix)]
		budget = maxBytes - len(suffix)
	} else {
		suffix = ""
	}
	if budget < 0 {
		budget = 0
	}
	b := []byte(stem)
	if len(b) > budget {
		b = b[:budget]
	}
	for len(b) > 0 && !utf8.Valid(b) {
		b = b[:len(b)-1]
	}
	truncatedStem := strings.TrimRight(string(b), " \t\r\n")
	if truncatedStem == "" || truncatedStem == "." || truncatedStem == ".." {
		fallback := "attachment" + suffix
		if suffix != "" && len(fallback) <= maxBytes {
			return fallback
		}
		return "attachment"
	}
	return truncatedStem + suffix
}

// StripHTML extracts readable plain text from HTML, dropping script/style blocks.
func StripHTML(rawHTML string) string {
	var out strings.Builder
	skipDepth := 0
	i := 0
	n := len(rawHTML)

	for i < n {
		if rawHTML[i] == '<' {
			// HTML comment
			if strings.HasPrefix(rawHTML[i:], "<!--") {
				end := strings.Index(rawHTML[i+4:], "-->")
				if end >= 0 {
					i = i + 4 + end + 3
					continue
				}
				break
			}
			end := strings.IndexByte(rawHTML[i+1:], '>')
			if end < 0 {
				if skipDepth == 0 {
					out.WriteString(rawHTML[i:])
				}
				break
			}
			tagContent := strings.TrimSpace(rawHTML[i+1 : i+1+end])
			i = i + 1 + end + 1
			if tagContent == "" || tagContent[0] == '!' || tagContent[0] == '?' {
				continue
			}
			isClose := false
			isSelfClose := false
			if tagContent[0] == '/' {
				isClose = true
				tagContent = strings.TrimSpace(tagContent[1:])
			}
			if strings.HasSuffix(tagContent, "/") {
				isSelfClose = true
				tagContent = strings.TrimSpace(tagContent[:len(tagContent)-1])
			}
			nameEnd := strings.IndexAny(tagContent, " \t\r\n/")
			tagName := tagContent
			if nameEnd >= 0 {
				tagName = tagContent[:nameEnd]
			}
			lower := strings.ToLower(tagName)
			if htmlSkipTags[lower] {
				if isSelfClose {
					continue
				}
				if isClose {
					if skipDepth > 0 {
						skipDepth--
					}
				} else {
					skipDepth++
				}
				continue
			}
			if htmlBlockTags[lower] && skipDepth == 0 {
				out.WriteByte('\n')
			}
			continue
		}
		nextTag := strings.IndexByte(rawHTML[i:], '<')
		var chunk string
		if nextTag < 0 {
			chunk = rawHTML[i:]
			i = n
		} else {
			chunk = rawHTML[i : i+nextTag]
			i += nextTag
		}
		if skipDepth == 0 {
			out.WriteString(html.UnescapeString(chunk))
		}
	}

	rawLines := strings.Split(out.String(), "\n")
	collapsed := make([]string, 0, len(rawLines))
	for _, line := range rawLines {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" && (len(collapsed) == 0 || collapsed[len(collapsed)-1] == "") {
			continue
		}
		collapsed = append(collapsed, trimmed)
	}
	return strings.TrimSpace(strings.Join(collapsed, "\n"))
}

// StripQuotedReply strips common trailing email quote blocks and reply separators.
func StripQuotedReply(text string) string {
	if strings.TrimSpace(text) == "" {
		return ""
	}
	rawLines := strings.Split(text, "\n")
	for i := range rawLines {
		rawLines[i] = strings.TrimSuffix(rawLines[i], "\r")
	}
	cutIndex := findReplySeparatorIndex(rawLines)
	lines := rawLines[:cutIndex]

	work := stripTrailingSignature(lines)
	for len(work) > 0 && strings.TrimSpace(work[len(work)-1]) == "" {
		work = work[:len(work)-1]
	}
	if !(len(work) > 0 && strings.HasPrefix(strings.TrimSpace(work[len(work)-1]), ">")) {
		work = append([]string(nil), lines...)
	}

	sawTrailingQuote := false
	work, sawTrailingQuote = popTrailingQuoteLines(work)
	if sawTrailingQuote {
		if attrStart, ok := findAttributionStart(work); ok {
			lines = work[:attrStart]
		}
	}

	cleaned := strings.TrimSpace(strings.Join(lines, "\n"))
	if cleaned != "" {
		return cleaned
	}
	return strings.TrimSpace(text)
}

func isOutlookSeparator(lines []string, idx int) bool {
	var checked []string
	for _, candidate := range lines[idx+1:] {
		if strings.TrimSpace(candidate) == "" {
			continue
		}
		checked = append(checked, candidate)
		if len(checked) >= 3 {
			break
		}
	}
	if len(checked) == 0 {
		return false
	}
	if outlookFromRe.MatchString(checked[0]) {
		return true
	}
	hits := 0
	for _, item := range checked {
		if outlookHeaderRe.MatchString(item) {
			hits++
		}
	}
	return hits >= 2
}

func findReplySeparatorIndex(lines []string) int {
	inFence := false
	for idx, line := range lines {
		if strings.HasPrefix(strings.TrimSpace(line), "```") {
			inFence = !inFence
			continue
		}
		if inFence {
			continue
		}
		if origMsgRe.MatchString(line) {
			return idx
		}
		if outlookRuleRe.MatchString(line) && isOutlookSeparator(lines, idx) {
			return idx
		}
	}
	return len(lines)
}

func stripTrailingSignature(lines []string) []string {
	end := len(lines)
	for end > 0 && strings.TrimSpace(lines[end-1]) == "" {
		end--
	}
	if end == 0 {
		return nil
	}
	start := max(end-maxTrailingSigLines, 0)
	for idx := end - 1; idx >= start; idx-- {
		if signatureDelimRe.MatchString(lines[idx]) {
			out := make([]string, idx)
			copy(out, lines[:idx])
			return out
		}
	}
	mobileStart := max(end-3, 0)
	for idx := end - 1; idx >= mobileStart; idx-- {
		if mobileFooterRe.MatchString(lines[idx]) {
			out := make([]string, idx)
			copy(out, lines[:idx])
			return out
		}
	}
	out := make([]string, end)
	copy(out, lines[:end])
	return out
}

func findAttributionStart(lines []string) (int, bool) {
	for len(lines) > 0 && strings.TrimSpace(lines[len(lines)-1]) == "" {
		lines = lines[:len(lines)-1]
	}
	if len(lines) == 0 {
		return 0, false
	}
	for span := 1; span <= maxAttributionLines; span++ {
		if len(lines) < span {
			continue
		}
		tail := lines[len(lines)-span:]
		invalid := false
		for _, item := range tail {
			trimmed := strings.TrimSpace(item)
			if trimmed == "" || strings.HasPrefix(strings.TrimLeft(item, " \t"), ">") {
				invalid = true
				break
			}
		}
		if invalid {
			continue
		}
		if !attributionStartR.MatchString(tail[0]) || !wroteEndRe.MatchString(tail[len(tail)-1]) {
			continue
		}
		parts := make([]string, len(tail))
		for i, item := range tail {
			parts[i] = strings.TrimSpace(item)
		}
		joined := strings.Join(parts, " ")
		if len(joined) <= maxAttributionChars && attributionRe.MatchString(joined) {
			return len(lines) - span, true
		}
	}
	return 0, false
}

func popTrailingQuoteLines(lines []string) ([]string, bool) {
	for len(lines) > 0 && strings.TrimSpace(lines[len(lines)-1]) == "" {
		lines = lines[:len(lines)-1]
	}
	sawQuote := false
	for len(lines) > 0 {
		stripped := strings.TrimSpace(lines[len(lines)-1])
		if stripped == "" {
			lines = lines[:len(lines)-1]
			continue
		}
		if strings.HasPrefix(stripped, ">") {
			sawQuote = true
			lines = lines[:len(lines)-1]
			continue
		}
		break
	}
	return lines, sawQuote
}
