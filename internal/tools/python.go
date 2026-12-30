package tools

import (
	"context"
	"encoding/json"
	"fmt"
	"time"

	"github.com/danielwijaya93/quartz/internal/core"
	"github.com/danielwijaya93/quartz/internal/kernel"
)

type pythonTool struct {
	cwd            string
	scratchDir     string
	kernel         *kernel.Runner
	defaultTimeout time.Duration
	maxTimeout     time.Duration
}

func (t *pythonTool) Def() core.ToolDef {
	return core.ToolDef{
		Type: "function",
		Function: core.ToolFunctionDef{
			Name:        "python",
			Description: "Stateless Python computation/scripting escape hatch (0 MB idle RAM; variables do not persist between calls).",
			Parameters: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"code": map[string]any{
						"type":        "string",
						"description": "Python code to execute.",
					},
					"timeout": map[string]any{
						"type":        "number",
						"description": "Optional timeout in seconds (default 60).",
					},
				},
				"required": []string{"code"},
			},
		},
	}
}

func (t *pythonTool) ReadOnly() bool { return false }

func (t *pythonTool) Execute(ctx context.Context, rawArgs string) (core.CellResult, error) {
	var args struct {
		Code    string   `json:"code"`
		Timeout *float64 `json:"timeout"`
	}
	if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("invalid arguments for python: %v", err)}, nil
	}
	if t.kernel == nil {
		return core.CellResult{OK: false, Stderr: "python kernel runner not configured"}, nil
	}
	timeout := resolveDuration(args.Timeout, t.defaultTimeout, t.maxTimeout)
	res, err := t.kernel.ExecCell(ctx, args.Code, kernel.ExecOptions{
		CWD:        t.cwd,
		ScratchDir: t.scratchDir,
		Timeout:    timeout,
	})
	if err != nil {
		return core.CellResult{OK: false, Stderr: err.Error()}, err
	}
	imgs := make([]core.ImageAttachment, 0, len(res.Images))
	for _, img := range res.Images {
		imgs = append(imgs, core.ImageAttachment{
			MimeType: img.MimeType,
			Data:     img.DataBase64,
			Label:    img.Label,
		})
	}
	return core.CellResult{
		OK:          res.OK,
		Stdout:      res.Stdout,
		Stderr:      res.Stderr,
		Images:      imgs,
		Attachments: res.Attachments,
	}, nil
}
