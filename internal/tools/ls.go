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

type lsTool struct {
	cwd string
}

func (t *lsTool) Def() core.ToolDef {
	return core.ToolDef{
		Type: "function",
		Function: core.ToolFunctionDef{
			Name:        "ls",
			Description: "List entries in a directory sorted directories-first with trailing '/'.",
			Parameters: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"path": map[string]any{
						"type":        "string",
						"description": "Directory path (default '.').",
					},
				},
			},
		},
	}
}

func (t *lsTool) ReadOnly() bool { return true }

func (t *lsTool) Execute(_ context.Context, rawArgs string) (core.CellResult, error) {
	var args struct {
		Path string `json:"path"`
	}
	if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("invalid arguments for ls: %v", err)}, nil
	}
	rawPath := args.Path
	if strings.TrimSpace(rawPath) == "" {
		rawPath = "."
	}
	resolved := resolvePath(rawPath, t.cwd)
	entries, err := os.ReadDir(resolved)
	if err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("cannot list %s: %v", rawPath, err)}, nil
	}
	type item struct {
		name  string
		isDir bool
	}
	items := make([]item, 0, len(entries))
	for _, e := range entries {
		items = append(items, item{name: e.Name(), isDir: e.IsDir()})
	}
	sort.Slice(items, func(i, j int) bool {
		if items[i].isDir != items[j].isDir {
			return items[i].isDir
		}
		li, lj := strings.ToLower(items[i].name), strings.ToLower(items[j].name)
		if li != lj {
			return li < lj
		}
		return items[i].name < items[j].name
	})
	if len(items) == 0 {
		return core.CellResult{OK: true, Stdout: "(empty directory)"}, nil
	}
	lines := make([]string, len(items))
	for i, it := range items {
		if it.isDir {
			lines[i] = it.name + "/"
		} else {
			lines[i] = it.name
		}
	}
	return core.CellResult{OK: true, Stdout: strings.Join(lines, "\n")}, nil
}
