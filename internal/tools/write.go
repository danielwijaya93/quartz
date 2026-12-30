package tools

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"github.com/danielwijaya93/quartz/internal/core"
)

type writeTool struct {
	cwd string
}

func (t *writeTool) Def() core.ToolDef {
	return core.ToolDef{
		Type: "function",
		Function: core.ToolFunctionDef{
			Name:        "write",
			Description: "Atomically write content to a file using temp+rename, creating parent directories as needed.",
			Parameters: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"path": map[string]any{
						"type":        "string",
						"description": "File path to write.",
					},
					"content": map[string]any{
						"type":        "string",
						"description": "Full file content to write.",
					},
				},
				"required": []string{"path", "content"},
			},
		},
	}
}

func (t *writeTool) ReadOnly() bool { return false }

func (t *writeTool) Execute(_ context.Context, rawArgs string) (core.CellResult, error) {
	var args struct {
		Path    string `json:"path"`
		Content string `json:"content"`
	}
	if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("invalid arguments for write: %v", err)}, nil
	}
	if strings.TrimSpace(args.Path) == "" {
		return core.CellResult{OK: false, Stderr: "write requires a non-empty 'path'"}, nil
	}
	resolved := resolvePath(args.Path, t.cwd)
	if err := atomicWriteFile(resolved, []byte(args.Content)); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("failed to write %s: %v", args.Path, err)}, nil
	}
	return core.CellResult{OK: true, Stdout: fmt.Sprintf("Wrote %d bytes to %s", len(args.Content), args.Path)}, nil
}

func atomicWriteFile(path string, data []byte) error {
	target := path
	if info, err := os.Lstat(path); err == nil && info.Mode()&os.ModeSymlink != 0 {
		if resolved, err := filepath.EvalSymlinks(path); err == nil {
			target = resolved
		}
	}
	dir := filepath.Dir(target)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}

	var mode os.FileMode = 0o644
	hasExistingMode := false
	if info, err := os.Stat(target); err == nil {
		mode = info.Mode().Perm()
		hasExistingMode = true
	}

	tmp, err := os.CreateTemp(dir, "."+filepath.Base(target)+".*.tmp")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpName)
		}
	}()

	if len(data) > 0 {
		if _, err := tmp.Write(data); err != nil {
			_ = tmp.Close()
			return err
		}
	}
	if hasExistingMode {
		if err := tmp.Chmod(mode); err != nil {
			_ = tmp.Close()
			return err
		}
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmpName, target); err != nil {
		return err
	}
	cleanup = false
	return nil
}
