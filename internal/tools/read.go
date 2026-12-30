package tools

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"github.com/danielwijaya93/quartz/internal/core"
)

const (
	defaultReadEndLines = 120
	maxReadBudgetBytes  = 12 * 1024
)

type readTool struct {
	cwd string
}

func (t *readTool) Def() core.ToolDef {
	return core.ToolDef{
		Type: "function",
		Function: core.ToolFunctionDef{
			Name:        "read",
			Description: "Read 1-based inclusive line ranges from one or more files (12 KiB budget; raw=true omits line numbers for edit).",
			Parameters: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"path": map[string]any{
						"type":        "string",
						"description": "File path to read.",
					},
					"paths": map[string]any{
						"type":        "array",
						"items":       map[string]any{"type": "string"},
						"description": "Multiple file paths to read in one call.",
					},
					"start": map[string]any{
						"type":        "integer",
						"description": "1-based starting line number (default 1).",
					},
					"end": map[string]any{
						"type":        "integer",
						"description": "1-based inclusive ending line number (default 120; 0 reads to EOF).",
					},
					"raw": map[string]any{
						"type":        "boolean",
						"description": "If true, omit line number prefixes (useful before edit).",
					},
				},
			},
		},
	}
}

func (t *readTool) ReadOnly() bool { return true }

func (t *readTool) Execute(_ context.Context, rawArgs string) (core.CellResult, error) {
	var args struct {
		Path  string   `json:"path"`
		Paths []string `json:"paths"`
		Start *int     `json:"start"`
		End   *int     `json:"end"`
		Raw   bool     `json:"raw"`
	}
	if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("invalid arguments for read: %v", err)}, nil
	}

	var targets []string
	if strings.TrimSpace(args.Path) != "" {
		targets = append(targets, args.Path)
	}
	for _, p := range args.Paths {
		if strings.TrimSpace(p) != "" {
			targets = append(targets, p)
		}
	}
	if len(targets) == 0 {
		return core.CellResult{OK: false, Stderr: "read requires 'path' or non-empty 'paths'"}, nil
	}

	start := 1
	if args.Start != nil && *args.Start > 0 {
		start = *args.Start
	}
	end := defaultReadEndLines
	if args.End != nil {
		end = *args.End
	}
	// end == 0 means read until EOF (subject to byte budget).
	stopAtEOF := end == 0

	if len(targets) == 1 {
		rawPath := targets[0]
		resolved := resolvePath(rawPath, t.cwd)
		info, err := os.Stat(resolved)
		if err != nil {
			hint := closestSiblingHint(resolved)
			return core.CellResult{OK: false, Stderr: fmt.Sprintf("No such file: %s%s", rawPath, hint)}, nil
		}
		if info.IsDir() {
			return core.CellResult{OK: false, Stderr: fmt.Sprintf("Expected a file, got a directory: %s (use ls)", rawPath)}, nil
		}
		body, s, lastRead, totalLines, truncatedAt, err := readSingleFile(resolved, start, end, stopAtEOF, args.Raw, maxReadBudgetBytes)
		if err != nil {
			return core.CellResult{OK: false, Stderr: err.Error()}, nil
		}
		if s > totalLines {
			return core.CellResult{OK: true, Stdout: fmt.Sprintf("(EOF: file has %d lines)", totalLines)}, nil
		}
		rawNote := ""
		if args.Raw {
			rawNote = ", raw=true"
		}
		if truncatedAt > 0 {
			return core.CellResult{
				OK:     true,
				Stdout: fmt.Sprintf("%s\n... [truncated at %d bytes; continue with read(%q, start=%d, end=%d%s)]", body, maxReadBudgetBytes, rawPath, truncatedAt, end, rawNote),
			}, nil
		}
		remaining := totalLines - lastRead
		if remaining > 0 {
			return core.CellResult{
				OK:     true,
				Stdout: fmt.Sprintf("%s\n\n--- [%d more lines; continue with read(%q, start=%d%s)] ---", body, remaining, rawPath, lastRead+1, rawNote),
			}, nil
		}
		return core.CellResult{OK: true, Stdout: body}, nil
	}

	var blocks []string
	remainingBudget := maxReadBudgetBytes
	for _, rawPath := range targets {
		resolved := resolvePath(rawPath, t.cwd)
		info, err := os.Stat(resolved)
		if err != nil || info.IsDir() {
			if err != nil {
				blocks = append(blocks, fmt.Sprintf("=== %s ===\n[missing: no such file%s]", rawPath, closestSiblingHint(resolved)))
			} else {
				blocks = append(blocks, fmt.Sprintf("=== %s ===\n[error: is a directory]", rawPath))
			}
			continue
		}
		if remainingBudget <= 0 {
			blocks = append(blocks, fmt.Sprintf("=== %s ===\n... [skipped: %d byte budget reached]", rawPath, maxReadBudgetBytes))
			continue
		}
		body, s, lastRead, totalLines, truncatedAt, err := readSingleFile(resolved, start, end, stopAtEOF, args.Raw, remainingBudget)
		if err != nil {
			blocks = append(blocks, fmt.Sprintf("=== %s ===\n[error: %v]", rawPath, err))
			continue
		}
		remainingBudget -= len(body)
		if s > totalLines {
			blocks = append(blocks, fmt.Sprintf("=== %s ===\n(EOF: file has %d lines)", rawPath, totalLines))
			continue
		}
		stoppedEarly := truncatedAt > 0 || (!stopAtEOF && totalLines > end)
		var header string
		if stoppedEarly {
			header = fmt.Sprintf("=== %s (%d-%d; more lines follow) ===", rawPath, s, lastRead)
		} else {
			header = fmt.Sprintf("=== %s (%d-%d of %d lines) ===", rawPath, s, lastRead, totalLines)
		}
		remaining := totalLines - lastRead
		if truncatedAt > 0 {
			body += fmt.Sprintf("\n--- [truncated at byte cap; continue with read(%q, start=%d)] ---", rawPath, truncatedAt)
		} else if !stopAtEOF && totalLines > end {
			body += fmt.Sprintf("\n--- [more lines; continue with read(%q, start=%d)] ---", rawPath, lastRead+1)
		} else if remaining > 0 {
			body += fmt.Sprintf("\n--- [%d more lines] ---", remaining)
		}
		blocks = append(blocks, header+"\n"+body)
	}
	return core.CellResult{OK: true, Stdout: strings.Join(blocks, "\n\n")}, nil
}

func readSingleFile(path string, start, end int, stopAtEOF, raw bool, budgetBytes int) (string, int, int, int, int, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", start, start - 1, 0, 0, err
	}
	defer func() { _ = f.Close() }()

	if start < 1 {
		start = 1
	}
	var out []string
	totalLines := 0
	lastRead := start - 1
	byteCount := 0
	truncatedAt := 0

	scanner := bufio.NewScanner(f)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		totalLines++
		if totalLines < start {
			continue
		}
		if !stopAtEOF && totalLines > end {
			continue
		}
		clean := strings.TrimRight(scanner.Text(), "\r")
		formatted := clean
		if !raw {
			formatted = fmt.Sprintf("%d: %s", totalLines, clean)
		}
		if len(out) == 0 && len(formatted) > budgetBytes {
			out = append(out, truncateUTF8(formatted, budgetBytes)+"... [line truncated]")
			lastRead = totalLines
			truncatedAt = totalLines + 1
			break
		}
		if len(out) > 0 && byteCount+len(formatted)+1 > budgetBytes {
			truncatedAt = totalLines
			break
		}
		out = append(out, formatted)
		byteCount += len(formatted) + 1
		lastRead = totalLines
	}
	if err := scanner.Err(); err != nil {
		return "", start, lastRead, totalLines, 0, err
	}
	return strings.Join(out, "\n"), start, lastRead, totalLines, truncatedAt, nil
}

func truncateUTF8(s string, maxBytes int) string {
	if len(s) <= maxBytes {
		return s
	}
	b := []byte(s[:maxBytes])
	for len(b) > 0 && (b[len(b)-1]&0xC0) == 0x80 {
		b = b[:len(b)-1]
	}
	if len(b) > 0 && (b[len(b)-1]&0xC0) == 0xC0 {
		b = b[:len(b)-1]
	}
	return string(b)
}

func closestSiblingHint(resolvedPath string) string {
	dir := filepath.Dir(resolvedPath)
	base := strings.ToLower(filepath.Base(resolvedPath))
	entries, err := os.ReadDir(dir)
	if err != nil || len(entries) == 0 {
		return ""
	}
	type candidate struct {
		name string
		dist int
	}
	var cands []candidate
	for _, e := range entries {
		name := e.Name()
		d := levenshtein(base, strings.ToLower(name))
		maxLen := len(base)
		if len(name) > maxLen {
			maxLen = len(name)
		}
		if maxLen > 0 && d <= maxLen/2+1 {
			cands = append(cands, candidate{name: name, dist: d})
		}
	}
	if len(cands) == 0 {
		return ""
	}
	sort.Slice(cands, func(i, j int) bool {
		if cands[i].dist != cands[j].dist {
			return cands[i].dist < cands[j].dist
		}
		return cands[i].name < cands[j].name
	})
	limit := 3
	if len(cands) < limit {
		limit = len(cands)
	}
	names := make([]string, limit)
	for i := 0; i < limit; i++ {
		names[i] = cands[i].name
	}
	return fmt.Sprintf(" (did you mean: %s?)", strings.Join(names, ", "))
}

func levenshtein(a, b string) int {
	ra := []rune(a)
	rb := []rune(b)
	if len(ra) == 0 {
		return len(rb)
	}
	if len(rb) == 0 {
		return len(ra)
	}
	prev := make([]int, len(rb)+1)
	for j := range prev {
		prev[j] = j
	}
	for i := 1; i <= len(ra); i++ {
		cur := make([]int, len(rb)+1)
		cur[0] = i
		for j := 1; j <= len(rb); j++ {
			cost := 1
			if ra[i-1] == rb[j-1] {
				cost = 0
			}
			del := prev[j] + 1
			ins := cur[j-1] + 1
			sub := prev[j-1] + cost
			m := del
			if ins < m {
				m = ins
			}
			if sub < m {
				m = sub
			}
			cur[j] = m
		}
		prev = cur
	}
	return prev[len(rb)]
}
