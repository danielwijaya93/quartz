package tools

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"sort"
	"strings"

	"github.com/danielwijaya93/quartz/internal/core"
)

const maxEditDiffBytes = 2000

type editTool struct {
	cwd string
}

type editPair struct {
	Old string `json:"old"`
	New string `json:"new"`
}

func (t *editTool) Def() core.ToolDef {
	return core.ToolDef{
		Type: "function",
		Function: core.ToolFunctionDef{
			Name:        "edit",
			Description: "Apply atomic multi-span (old, new) replacements to a file, checking for unique matches and overlaps, and returning a unified diff.",
			Parameters: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"path": map[string]any{
						"type":        "string",
						"description": "File path to edit.",
					},
					"edits": map[string]any{
						"type":        "array",
						"description": "List of non-overlapping {old, new} replacements matched against original file text.",
						"items": map[string]any{
							"type": "object",
							"properties": map[string]any{
								"old": map[string]any{"type": "string"},
								"new": map[string]any{"type": "string"},
							},
							"required": []string{"old", "new"},
						},
					},
				},
				"required": []string{"path", "edits"},
			},
		},
	}
}

func (t *editTool) ReadOnly() bool { return false }

func (t *editTool) Execute(_ context.Context, rawArgs string) (core.CellResult, error) {
	var args struct {
		Path  string     `json:"path"`
		Edits []editPair `json:"edits"`
	}
	if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("invalid arguments for edit: %v", err)}, nil
	}
	if strings.TrimSpace(args.Path) == "" {
		return core.CellResult{OK: false, Stderr: "edit requires a non-empty 'path'"}, nil
	}
	if len(args.Edits) == 0 {
		return core.CellResult{OK: false, Stderr: "edit requires at least one {old, new} pair in 'edits'"}, nil
	}
	for i, ep := range args.Edits {
		if ep.Old == "" {
			return core.CellResult{OK: false, Stderr: fmt.Sprintf("edits[%d].old must be non-empty", i)}, nil
		}
	}

	resolved := resolvePath(args.Path, t.cwd)
	rawBytes, err := os.ReadFile(resolved)
	if err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("cannot read %s: %v%s", args.Path, err, closestSiblingHint(resolved))}, nil
	}
	hasCRLF := strings.Contains(string(rawBytes), "\r\n")
	text := string(rawBytes)

	type span struct {
		start int
		end   int
		rep   string
	}
	spans := make([]span, 0, len(args.Edits))
	for i, ep := range args.Edits {
		oldStr := ep.Old
		newStr := ep.New
		if !strings.Contains(text, oldStr) {
			if hasCRLF && !strings.Contains(oldStr, "\r\n") && strings.Contains(oldStr, "\n") {
				adapted := strings.ReplaceAll(oldStr, "\n", "\r\n")
				if strings.Contains(text, adapted) {
					oldStr = adapted
				}
			} else if !hasCRLF && strings.Contains(oldStr, "\r\n") {
				adapted := strings.ReplaceAll(oldStr, "\r\n", "\n")
				if strings.Contains(text, adapted) {
					oldStr = adapted
				}
			}
		}
		if hasCRLF && !strings.Contains(newStr, "\r\n") && strings.Contains(newStr, "\n") {
			newStr = strings.ReplaceAll(newStr, "\n", "\r\n")
		}

		count := strings.Count(text, oldStr)
		if count == 1 {
			start := strings.Index(text, oldStr)
			spans = append(spans, span{start: start, end: start + len(oldStr), rep: newStr})
		} else if count > 1 {
			lines := matchLineNumbers(text, oldStr, 8)
			return core.CellResult{
				OK:     false,
				Stderr: fmt.Sprintf("edit %d: target text matched %d times in %s (lines %s); provide more context", i+1, count, args.Path, strings.Join(lines, ", ")),
			}, nil
		} else {
			start, end, ok := findUniqueRstripSpan(text, oldStr)
			if !ok {
				return core.CellResult{
					OK:     false,
					Stderr: fmt.Sprintf("edit %d: target text not found in %s", i+1, args.Path),
				}, nil
			}
			spans = append(spans, span{start: start, end: end, rep: newStr})
		}
	}

	sort.Slice(spans, func(i, j int) bool {
		return spans[i].start < spans[j].start
	})
	for i := 1; i < len(spans); i++ {
		if spans[i].start < spans[i-1].end {
			return core.CellResult{
				OK:     false,
				Stderr: "edits overlap in the same file region; merge nearby changes into one edit",
			}, nil
		}
	}

	var b strings.Builder
	pos := 0
	for _, sp := range spans {
		b.WriteString(text[pos:sp.start])
		b.WriteString(sp.rep)
		pos = sp.end
	}
	b.WriteString(text[pos:])
	updated := b.String()

	if err := atomicWriteFile(resolved, []byte(updated)); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("failed to write %s: %v", args.Path, err)}, nil
	}

	diff := buildUnifiedDiff(args.Path, text, updated, 2)
	if diff == "" {
		return core.CellResult{OK: true, Stdout: fmt.Sprintf("Updated %s (no changes)", args.Path)}, nil
	}
	if len(diff) > maxEditDiffBytes {
		diff = truncateUTF8(diff, maxEditDiffBytes) + "\n... [diff truncated]"
	}
	return core.CellResult{OK: true, Stdout: fmt.Sprintf("Updated %s\n%s", args.Path, diff)}, nil
}

func matchLineNumbers(text, oldStr string, limit int) []string {
	var out []string
	pos := 0
	for len(out) < limit {
		idx := strings.Index(text[pos:], oldStr)
		if idx < 0 {
			break
		}
		abs := pos + idx
		line := strings.Count(text[:abs], "\n") + 1
		out = append(out, fmt.Sprintf("%d", line))
		pos = abs + len(oldStr)
	}
	return out
}

func findUniqueRstripSpan(text, oldStr string) (int, int, bool) {
	if oldStr == "" {
		return 0, 0, false
	}
	oldLines := strings.Split(strings.ReplaceAll(oldStr, "\r\n", "\n"), "\n")
	if strings.HasSuffix(oldStr, "\n") && len(oldLines) > 0 && oldLines[len(oldLines)-1] == "" {
		oldLines = oldLines[:len(oldLines)-1]
	}
	for i := range oldLines {
		oldLines[i] = strings.TrimRight(oldLines[i], " \t")
	}
	if len(oldLines) == 0 {
		return 0, 0, false
	}

	rawLines := splitKeepEnds(text)
	stripped := make([]string, len(rawLines))
	for i, l := range rawLines {
		stripped[i] = strings.TrimRight(strings.TrimRight(l, "\r\n"), " \t")
	}

	n := len(oldLines)
	matchIdx := -1
	matches := 0
	for i := 0; i <= len(stripped)-n; i++ {
		if stripped[i] != oldLines[0] {
			continue
		}
		ok := true
		for k := 1; k < n; k++ {
			if stripped[i+k] != oldLines[k] {
				ok = false
				break
			}
		}
		if ok {
			matches++
			matchIdx = i
			if matches > 1 {
				return 0, 0, false
			}
		}
	}
	if matches != 1 {
		return 0, 0, false
	}
	start := 0
	for i := 0; i < matchIdx; i++ {
		start += len(rawLines[i])
	}
	spanStr := strings.Join(rawLines[matchIdx:matchIdx+n], "")
	if !strings.HasSuffix(oldStr, "\n") && !strings.HasSuffix(oldStr, "\r") {
		spanStr = strings.TrimRight(spanStr, "\r\n")
	}
	return start, start + len(spanStr), true
}

func splitKeepEnds(s string) []string {
	var out []string
	start := 0
	for i := 0; i < len(s); i++ {
		if s[i] == '\n' {
			out = append(out, s[start:i+1])
			start = i + 1
		}
	}
	if start < len(s) {
		out = append(out, s[start:])
	}
	return out
}

// buildUnifiedDiff produces a compact unified diff between oldText and newText.
func buildUnifiedDiff(path, oldText, newText string, contextLines int) string {
	if oldText == newText {
		return ""
	}
	a := splitLinesNoEOL(oldText)
	b := splitLinesNoEOL(newText)

	// Find common prefix and suffix to keep the diff fast and small.
	prefix := 0
	for prefix < len(a) && prefix < len(b) && a[prefix] == b[prefix] {
		prefix++
	}
	suffix := 0
	for suffix < len(a)-prefix && suffix < len(b)-prefix && a[len(a)-1-suffix] == b[len(b)-1-suffix] {
		suffix++
	}

	aStart := prefix - contextLines
	if aStart < 0 {
		aStart = 0
	}
	aEnd := len(a) - suffix + contextLines
	if aEnd > len(a) {
		aEnd = len(a)
	}
	bStart := prefix - contextLines
	if bStart < 0 {
		bStart = 0
	}
	bEnd := len(b) - suffix + contextLines
	if bEnd > len(b) {
		bEnd = len(b)
	}

	var out strings.Builder
	fmt.Fprintf(&out, "--- a/%s\n+++ b/%s\n", path, path)
	fmt.Fprintf(&out, "@@ -%d,%d +%d,%d @@\n", aStart+1, aEnd-aStart, bStart+1, bEnd-bStart)
	for i := aStart; i < prefix; i++ {
		out.WriteByte(' ')
		out.WriteString(a[i])
		out.WriteByte('\n')
	}
	for i := prefix; i < len(a)-suffix; i++ {
		out.WriteByte('-')
		out.WriteString(a[i])
		out.WriteByte('\n')
	}
	for i := prefix; i < len(b)-suffix; i++ {
		out.WriteByte('+')
		out.WriteString(b[i])
		out.WriteByte('\n')
	}
	for i := len(a) - suffix; i < aEnd; i++ {
		out.WriteByte(' ')
		out.WriteString(a[i])
		out.WriteByte('\n')
	}
	return strings.TrimRight(out.String(), "\n")
}

func splitLinesNoEOL(s string) []string {
	if s == "" {
		return nil
	}
	norm := strings.ReplaceAll(s, "\r\n", "\n")
	lines := strings.Split(norm, "\n")
	if len(lines) > 0 && lines[len(lines)-1] == "" {
		lines = lines[:len(lines)-1]
	}
	return lines
}
