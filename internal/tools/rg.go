package tools

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/danielwijaya93/quartz/internal/core"
)

const (
	defaultRGMaxHits = 100
	maxRGOutputBytes = 32 * 1024
)

type rgTool struct {
	cwd string
}

func (t *rgTool) Def() core.ToolDef {
	return core.ToolDef{
		Type: "function",
		Function: core.ToolFunctionDef{
			Name:        "rg",
			Description: "Search files for a regex or literal pattern using ripgrep (with pure-Go regexp fallback).",
			Parameters: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"pattern": map[string]any{
						"type":        "string",
						"description": "Regex pattern (or literal string when fixed=true).",
					},
					"path": map[string]any{
						"type":        "string",
						"description": "File or directory to search (default '.').",
					},
					"glob": map[string]any{
						"type":        "string",
						"description": "Optional filename glob filter (e.g. '*.go').",
					},
					"fixed": map[string]any{
						"type":        "boolean",
						"description": "Treat pattern as a literal fixed string.",
					},
					"context": map[string]any{
						"type":        "integer",
						"description": "Lines of context around each match.",
					},
					"max_hits": map[string]any{
						"type":        "integer",
						"description": "Maximum number of matching lines (default 100).",
					},
				},
				"required": []string{"pattern"},
			},
		},
	}
}

func (t *rgTool) ReadOnly() bool { return true }

func (t *rgTool) Execute(ctx context.Context, rawArgs string) (core.CellResult, error) {
	var args struct {
		Pattern string `json:"pattern"`
		Path    string `json:"path"`
		Glob    string `json:"glob"`
		Fixed   bool   `json:"fixed"`
		Context int    `json:"context"`
		MaxHits *int   `json:"max_hits"`
	}
	if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("invalid arguments for rg: %v", err)}, nil
	}
	if args.Pattern == "" {
		return core.CellResult{OK: false, Stderr: "rg requires a non-empty 'pattern'"}, nil
	}
	rawPath := strings.TrimSpace(args.Path)
	if rawPath == "" {
		rawPath = "."
	}
	maxHits := defaultRGMaxHits
	if args.MaxHits != nil && *args.MaxHits > 0 {
		maxHits = *args.MaxHits
	}
	ctxLines := args.Context
	if ctxLines < 0 {
		ctxLines = 0
	}

	target := resolvePath(rawPath, t.cwd)
	if _, err := os.Stat(target); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("No such path: %s", rawPath)}, nil
	}

	if rgPath, err := exec.LookPath("rg"); err == nil {
		return runRGBinary(ctx, rgPath, args.Pattern, target, args.Glob, args.Fixed, ctxLines, maxHits)
	}
	return runRGFallback(ctx, args.Pattern, target, args.Glob, args.Fixed, ctxLines, maxHits)
}

func runRGBinary(ctx context.Context, rgBin, pattern, target, glob string, fixed bool, ctxLines, maxHits int) (core.CellResult, error) {
	argv := []string{"--no-heading", "--line-number", "--color=never", "--max-count", strconv.Itoa(maxHits)}
	if fixed {
		argv = append(argv, "--fixed-strings")
	}
	if glob != "" {
		argv = append(argv, "--glob", glob)
	}
	if ctxLines > 0 {
		argv = append(argv, "-C", strconv.Itoa(ctxLines))
	}
	argv = append(argv, "--", pattern, target)

	runCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	cmd := exec.CommandContext(runCtx, rgBin, argv...)
	cmd.WaitDelay = 2 * time.Second
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	err := cmd.Run()
	if err != nil {
		var exitErr *exec.ExitError
		if errors.As(err, &exitErr) && exitErr.ExitCode() == 1 {
			return core.CellResult{OK: true, Stdout: "(no matches)"}, nil
		}
		if ctx.Err() != nil {
			return core.CellResult{}, ctx.Err()
		}
		msg := strings.TrimSpace(stderr.String())
		if msg == "" {
			msg = err.Error()
		}
		return core.CellResult{OK: false, Stderr: msg}, nil
	}

	out := strings.TrimRight(stdout.String(), "\n")
	if out == "" {
		return core.CellResult{OK: true, Stdout: "(no matches)"}, nil
	}
	lines := strings.Split(out, "\n")
	if len(lines) > maxHits && ctxLines == 0 {
		out = strings.Join(lines[:maxHits], "\n") + fmt.Sprintf("\n... [truncated at %d hits]", maxHits)
	}
	if len(out) > maxRGOutputBytes {
		out = truncateUTF8(out, maxRGOutputBytes) + "\n... [output truncated]"
	}
	return core.CellResult{OK: true, Stdout: out}, nil
}

func runRGFallback(ctx context.Context, pattern, target, glob string, fixed bool, ctxLines, maxHits int) (core.CellResult, error) {
	rePat := pattern
	if fixed {
		rePat = regexp.QuoteMeta(pattern)
	}
	re, err := regexp.Compile(rePat)
	if err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("invalid regex %q: %v", pattern, err)}, nil
	}

	var results []string
	hits := 0
	outBytes := 0
	truncated := false

	scanFile := func(filePath, displayPath string) error {
		f, err := os.Open(filePath)
		if err != nil {
			return nil
		}
		defer func() { _ = f.Close() }()

		var lines []string
		sc := bufio.NewScanner(f)
		sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
		for sc.Scan() {
			text := sc.Text()
			if strings.IndexByte(text, 0) >= 0 {
				return nil // skip binary file
			}
			lines = append(lines, strings.TrimRight(text, "\r"))
		}
		if sc.Err() != nil {
			return nil
		}

		printed := make(map[int]bool)
		for i, line := range lines {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			if !re.MatchString(line) {
				continue
			}
			hits++
			lo := i - ctxLines
			if lo < 0 {
				lo = 0
			}
			hi := i + ctxLines
			if hi >= len(lines) {
				hi = len(lines) - 1
			}
			for j := lo; j <= hi; j++ {
				if printed[j] {
					continue
				}
				printed[j] = true
				sep := ":"
				if j != i {
					sep = "-"
				}
				entry := fmt.Sprintf("%s%s%d%s%s", displayPath, sep, j+1, sep, lines[j])
				if outBytes+len(entry)+1 > maxRGOutputBytes {
					truncated = true
					return fs.SkipAll
				}
				results = append(results, entry)
				outBytes += len(entry) + 1
			}
			if hits >= maxHits {
				truncated = true
				return fs.SkipAll
			}
		}
		return nil
	}

	info, err := os.Stat(target)
	if err != nil {
		return core.CellResult{OK: false, Stderr: err.Error()}, nil
	}
	if !info.IsDir() {
		if err := scanFile(target, target); err != nil && ctx.Err() != nil {
			return core.CellResult{}, ctx.Err()
		}
	} else {
		err = filepath.WalkDir(target, func(p string, d fs.DirEntry, walkErr error) error {
			if walkErr != nil {
				return nil
			}
			if ctx.Err() != nil {
				return ctx.Err()
			}
			if d.IsDir() {
				if p != target && ignoredDirs[d.Name()] {
					return filepath.SkipDir
				}
				return nil
			}
			rel, relErr := filepath.Rel(target, p)
			if relErr != nil {
				rel = p
			}
			relSlash := filepath.ToSlash(rel)
			if glob != "" && !matchGlob(glob, d.Name()) && !matchGlob(glob, relSlash) {
				return nil
			}
			return scanFile(p, relSlash)
		})
		if err != nil && ctx.Err() != nil {
			return core.CellResult{}, ctx.Err()
		}
	}

	if len(results) == 0 {
		return core.CellResult{OK: true, Stdout: "(no matches)"}, nil
	}
	out := strings.Join(results, "\n")
	if truncated {
		out += fmt.Sprintf("\n... [truncated at %d hits]", maxHits)
	}
	return core.CellResult{OK: true, Stdout: out}, nil
}
