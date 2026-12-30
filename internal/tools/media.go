package tools

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"mime"
	"os"
	"path/filepath"
	"strings"

	"github.com/danielwijaya93/quartz/internal/core"
)

const maxViewImageBytes = 10 * 1024 * 1024 // 10 MiB

type attachFileTool struct {
	cwd string
}

func (t *attachFileTool) Def() core.ToolDef {
	return core.ToolDef{
		Type: "function",
		Function: core.ToolFunctionDef{
			Name:        "attach_file",
			Description: "Attach a regular file from disk so the user can download or open it in the reply.",
			Parameters: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"path": map[string]any{
						"type":        "string",
						"description": "Path to the file to attach.",
					},
					"label": map[string]any{
						"type":        "string",
						"description": "Optional display label for the attachment.",
					},
				},
				"required": []string{"path"},
			},
		},
	}
}

func (t *attachFileTool) ReadOnly() bool { return true }

func (t *attachFileTool) Execute(_ context.Context, rawArgs string) (core.CellResult, error) {
	var args struct {
		Path  string `json:"path"`
		Label string `json:"label"`
	}
	if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("invalid arguments for attach_file: %v", err)}, nil
	}
	if strings.TrimSpace(args.Path) == "" {
		return core.CellResult{OK: false, Stderr: "attach_file requires a non-empty 'path'"}, nil
	}
	resolved := resolvePath(args.Path, t.cwd)
	abs, err := filepath.Abs(resolved)
	if err == nil {
		resolved = abs
	}
	info, err := os.Stat(resolved)
	if err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("No such file: %s%s", args.Path, closestSiblingHint(resolved))}, nil
	}
	if info.IsDir() {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("Expected a file, got a directory: %s", args.Path)}, nil
	}
	if !info.Mode().IsRegular() {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("Not a regular file: %s", args.Path)}, nil
	}
	name := strings.TrimSpace(args.Label)
	if name == "" {
		name = filepath.Base(resolved)
	}
	mt := guessMimeType(resolved)
	return core.CellResult{
		OK:          true,
		Stdout:      fmt.Sprintf("Attached %s (%s, %d B) for download", name, mt, info.Size()),
		Attachments: []string{resolved},
	}, nil
}

type viewImageTool struct {
	cwd string
}

func (t *viewImageTool) Def() core.ToolDef {
	return core.ToolDef{
		Type: "function",
		Function: core.ToolFunctionDef{
			Name:        "view_image",
			Description: "Attach an image file (<=10 MiB) from disk so the model can inspect it visually on the next step.",
			Parameters: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"path": map[string]any{
						"type":        "string",
						"description": "Path to the image file.",
					},
				},
				"required": []string{"path"},
			},
		},
	}
}

func (t *viewImageTool) ReadOnly() bool { return true }

func (t *viewImageTool) Execute(_ context.Context, rawArgs string) (core.CellResult, error) {
	var args struct {
		Path string `json:"path"`
	}
	if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("invalid arguments for view_image: %v", err)}, nil
	}
	if strings.TrimSpace(args.Path) == "" {
		return core.CellResult{OK: false, Stderr: "view_image requires a non-empty 'path'"}, nil
	}
	resolved := resolvePath(args.Path, t.cwd)
	info, err := os.Stat(resolved)
	if err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("No such file: %s%s", args.Path, closestSiblingHint(resolved))}, nil
	}
	if info.IsDir() {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("Expected a file, got a directory: %s", args.Path)}, nil
	}
	if info.Size() > maxViewImageBytes {
		return core.CellResult{
			OK:     false,
			Stderr: fmt.Sprintf("Image too large (%d bytes; max %d bytes): %s", info.Size(), maxViewImageBytes, args.Path),
		}, nil
	}
	data, err := os.ReadFile(resolved)
	if err != nil {
		return core.CellResult{OK: false, Stderr: err.Error()}, nil
	}
	mt := guessMimeType(resolved)
	label := filepath.Base(resolved)
	return core.CellResult{
		OK:     true,
		Stdout: fmt.Sprintf("Attached %s (%s, %d B) for viewing", label, mt, len(data)),
		Images: []core.ImageAttachment{
			{
				MimeType: mt,
				Data:     base64.StdEncoding.EncodeToString(data),
				Label:    label,
			},
		},
	}, nil
}

func guessMimeType(p string) string {
	switch strings.ToLower(filepath.Ext(p)) {
	case ".png":
		return "image/png"
	case ".jpg", ".jpeg":
		return "image/jpeg"
	case ".gif":
		return "image/gif"
	case ".webp":
		return "image/webp"
	case ".svg":
		return "image/svg+xml"
	case ".bmp":
		return "image/bmp"
	}
	if mt := mime.TypeByExtension(filepath.Ext(p)); mt != "" {
		return mt
	}
	return "application/octet-stream"
}
