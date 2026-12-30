package tools

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"strings"
	"time"

	"github.com/danielwijaya93/quartz/internal/background"
	"github.com/danielwijaya93/quartz/internal/core"
	"github.com/danielwijaya93/quartz/internal/kernel"
)

type bashTool struct {
	cwd            string
	kernel         *kernel.Runner
	bg             *background.Manager
	defaultTimeout time.Duration
	maxTimeout     time.Duration
}

func (t *bashTool) Def() core.ToolDef {
	return core.ToolDef{
		Type: "function",
		Function: core.ToolFunctionDef{
			Name:        "bash",
			Description: "Execute a bash command in the foreground, or manage detached background jobs (background=true, action='jobs'|'kill'|'wait').",
			Parameters: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"command": map[string]any{
						"type":        "string",
						"description": "Shell command to execute.",
					},
					"timeout": map[string]any{
						"type":        "number",
						"description": "Optional timeout in seconds (default 120).",
					},
					"background": map[string]any{
						"type":        "boolean",
						"description": "Run detached in the background and return a job ID immediately.",
					},
					"action": map[string]any{
						"type":        "string",
						"enum":        []string{"run", "jobs", "kill", "wait"},
						"description": "Action to perform (default 'run').",
					},
					"id": map[string]any{
						"type":        "string",
						"description": "Job ID for action='kill' or action='wait'.",
					},
				},
			},
		},
	}
}

func (t *bashTool) ReadOnly() bool { return false }

func (t *bashTool) Execute(ctx context.Context, rawArgs string) (core.CellResult, error) {
	var args struct {
		Command    string   `json:"command"`
		Cmd        string   `json:"cmd"`
		Timeout    *float64 `json:"timeout"`
		Background bool     `json:"background"`
		Action     string   `json:"action"`
		ID         string   `json:"id"`
	}
	if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("invalid arguments for bash: %v", err)}, nil
	}

	action := strings.ToLower(strings.TrimSpace(args.Action))
	if action == "" {
		action = "run"
	}
	timeout := resolveDuration(args.Timeout, t.defaultTimeout, t.maxTimeout)

	switch action {
	case "jobs":
		if t.bg == nil {
			return core.CellResult{OK: false, Stderr: "background job manager not configured"}, nil
		}
		jobs := t.bg.List()
		if len(jobs) == 0 {
			return core.CellResult{OK: true, Stdout: "(no background jobs)"}, nil
		}
		lines := make([]string, 0, len(jobs))
		for _, j := range jobs {
			lines = append(lines, fmt.Sprintf("id=%s pid=%d status=%s exit=%d dur=%.1fs cmd=%s",
				j.ID, j.PID, j.Status, j.ExitCode, j.Duration.Seconds(), j.Command))
		}
		return core.CellResult{OK: true, Stdout: strings.Join(lines, "\n")}, nil

	case "kill":
		if t.bg == nil {
			return core.CellResult{OK: false, Stderr: "background job manager not configured"}, nil
		}
		id := strings.TrimSpace(args.ID)
		if id == "" {
			return core.CellResult{OK: false, Stderr: "bash action='kill' requires 'id'"}, nil
		}
		if err := t.bg.Kill(id); err != nil {
			return core.CellResult{OK: false, Stderr: err.Error()}, nil
		}
		return core.CellResult{OK: true, Stdout: fmt.Sprintf("Killed job %s", id)}, nil

	case "wait":
		if t.bg == nil {
			return core.CellResult{OK: false, Stderr: "background job manager not configured"}, nil
		}
		id := strings.TrimSpace(args.ID)
		if id == "" {
			return core.CellResult{OK: false, Stderr: "bash action='wait' requires 'id'"}, nil
		}
		waitCtx, cancel := context.WithTimeout(ctx, timeout)
		defer cancel()
		ticker := time.NewTicker(100 * time.Millisecond)
		defer ticker.Stop()
		for {
			job, ok := t.bg.Get(id)
			if !ok {
				return core.CellResult{OK: false, Stderr: fmt.Sprintf("job %s not found", id)}, nil
			}
			if job.Status != background.StatusRunning {
				return core.CellResult{OK: job.Status == background.StatusCompleted, Stdout: job.FormatNotice()}, nil
			}
			select {
			case <-waitCtx.Done():
				return core.CellResult{OK: false, Stderr: fmt.Sprintf("timed out waiting for job %s (still running)", id)}, nil
			case <-ticker.C:
			}
		}

	case "run":
		cmd := args.Command
		if cmd == "" {
			cmd = args.Cmd
		}
		if strings.TrimSpace(cmd) == "" {
			return core.CellResult{OK: false, Stderr: "bash requires a non-empty 'command'"}, nil
		}
		if args.Background {
			if t.bg == nil {
				return core.CellResult{OK: false, Stderr: "background job manager not configured"}, nil
			}
			job, err := t.bg.Start(context.Background(), cmd, t.cwd)
			if err != nil {
				return core.CellResult{OK: false, Stderr: err.Error()}, nil
			}
			return core.CellResult{
				OK:     true,
				Stdout: fmt.Sprintf("Started background job id=%s pid=%d command=%q", job.ID, job.PID, job.Command),
			}, nil
		}
		if t.kernel == nil {
			return core.CellResult{OK: false, Stderr: "kernel runner not configured"}, nil
		}
		res, err := t.kernel.ExecBash(ctx, cmd, t.cwd, timeout)
		if err != nil {
			return core.CellResult{OK: false, Stderr: err.Error()}, err
		}
		return core.CellResult{
			OK:     res.OK,
			Stdout: res.Stdout,
			Stderr: res.Stderr,
		}, nil

	default:
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("unknown bash action %q (use run, jobs, kill, or wait)", action)}, nil
	}
}

func resolveDuration(raw *float64, defaultTimeout, maxTimeout time.Duration) time.Duration {
	if raw == nil {
		return defaultTimeout
	}
	v := *raw
	if math.IsNaN(v) || math.IsInf(v, 0) || v <= 0 {
		return defaultTimeout
	}
	if v >= maxTimeout.Seconds() {
		return maxTimeout
	}
	return time.Duration(v * float64(time.Second))
}
