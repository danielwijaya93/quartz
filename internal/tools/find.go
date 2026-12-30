package tools

import (
	"context"
	"encoding/json"
	"fmt"
	"io/fs"
	"path"
	"path/filepath"
	"strings"

	"github.com/danielwijaya93/quartz/internal/core"
)

var ignoredDirs = map[string]bool{
	".git":          true,
	".venv":         true,
	"venv":          true,
	"node_modules":  true,
	"__pycache__":   true,
	".mypy_cache":   true,
	".pytest_cache": true,
	".ruff_cache":   true,
	".tox":          true,
}

type findTool struct {
	cwd string
}

func (t *findTool) Def() core.ToolDef {
	return core.ToolDef{
		Type: "function",
		Function: core.ToolFunctionDef{
			Name:        "find",
			Description: "Find files matching a glob pattern, skipping .git, .venv, node_modules, and __pycache__.",
			Parameters: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"pattern": map[string]any{
						"type":        "string",
						"description": "Glob pattern to match file name or relative path (default '*').",
					},
					"path": map[string]any{
						"type":        "string",
						"description": "Root directory to search (default '.').",
					},
					"limit": map[string]any{
						"type":        "integer",
						"description": "Maximum number of results (default 200).",
					},
				},
			},
		},
	}
}

func (t *findTool) ReadOnly() bool { return true }

func (t *findTool) Execute(ctx context.Context, rawArgs string) (core.CellResult, error) {
	var args struct {
		Pattern string `json:"pattern"`
		Path    string `json:"path"`
		Limit   *int   `json:"limit"`
	}
	if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("invalid arguments for find: %v", err)}, nil
	}
	pattern := strings.TrimSpace(args.Pattern)
	if pattern == "" {
		pattern = "*"
	}
	rawPath := strings.TrimSpace(args.Path)
	if rawPath == "" {
		rawPath = "."
	}
	limit := 200
	if args.Limit != nil && *args.Limit > 0 {
		limit = *args.Limit
	}

	root := resolvePath(rawPath, t.cwd)
	var hits []string
	truncated := false
	err := filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if d.IsDir() {
			if p != root && ignoredDirs[d.Name()] {
				return filepath.SkipDir
			}
			return nil
		}
		rel, err := filepath.Rel(root, p)
		if err != nil {
			return nil
		}
		relSlash := filepath.ToSlash(rel)
		if matchGlob(pattern, d.Name()) || matchGlob(pattern, relSlash) {
			hits = append(hits, relSlash)
			if len(hits) >= limit {
				truncated = true
				return fs.SkipAll
			}
		}
		return nil
	})
	if err != nil && ctx.Err() != nil {
		return core.CellResult{}, ctx.Err()
	}
	if len(hits) == 0 {
		return core.CellResult{OK: true, Stdout: "(no matches)"}, nil
	}
	out := strings.Join(hits, "\n")
	if truncated {
		out += fmt.Sprintf("\n... [limit %d reached]", limit)
	}
	return core.CellResult{OK: true, Stdout: out}, nil
}

func matchGlob(pattern, name string) bool {
	if pattern == "*" {
		return true
	}
	ok, err := path.Match(pattern, name)
	return err == nil && ok
}
