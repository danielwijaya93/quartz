package tools

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"sync"

	"github.com/danielwijaya93/quartz/internal/core"
)

// TodoItem represents one item in the agent's task checklist.
type TodoItem struct {
	Text   string `json:"text"`
	Status string `json:"status"` // pending | in_progress | completed
}

// TodoTool maintains an in-memory checklist and notifies OnUpdate when changed.
type TodoTool struct {
	mu       sync.RWMutex
	items    []TodoItem
	onUpdate func([]TodoItem) error
}

// NewTodoTool constructs a TodoTool with an optional change callback.
func NewTodoTool(onUpdate func([]TodoItem) error) *TodoTool {
	return &TodoTool{onUpdate: onUpdate}
}

// Snapshot returns a copy of the current checklist.
func (t *TodoTool) Snapshot() []TodoItem {
	t.mu.RLock()
	defer t.mu.RUnlock()
	if len(t.items) == 0 {
		return nil
	}
	cp := make([]TodoItem, len(t.items))
	copy(cp, t.items)
	return cp
}

func (t *TodoTool) Def() core.ToolDef {
	return core.ToolDef{
		Type: "function",
		Function: core.ToolFunctionDef{
			Name:        "update_todo",
			Description: "Update the user-visible task checklist (items have {text, status: pending|in_progress|completed}; pass [] to clear).",
			Parameters: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"todos": map[string]any{
						"type":        "array",
						"description": "Ordered list of todo items, or [] to clear.",
						"items": map[string]any{
							"type": "object",
							"properties": map[string]any{
								"text":   map[string]any{"type": "string"},
								"status": map[string]any{"type": "string", "enum": []string{"pending", "in_progress", "completed"}},
							},
							"required": []string{"text", "status"},
						},
					},
				},
				"required": []string{"todos"},
			},
		},
	}
}

func (t *TodoTool) ReadOnly() bool { return false }

func (t *TodoTool) Execute(_ context.Context, rawArgs string) (core.CellResult, error) {
	var args struct {
		Todos []TodoItem `json:"todos"`
	}
	if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
		return core.CellResult{OK: false, Stderr: fmt.Sprintf("invalid arguments for update_todo: %v", err)}, nil
	}
	cleaned := make([]TodoItem, 0, len(args.Todos))
	for i, it := range args.Todos {
		text := strings.TrimSpace(it.Text)
		if text == "" {
			return core.CellResult{OK: false, Stderr: fmt.Sprintf("todos[%d].text must be non-empty", i)}, nil
		}
		status := strings.ToLower(strings.TrimSpace(it.Status))
		switch status {
		case "pending", "in_progress", "completed":
		default:
			return core.CellResult{OK: false, Stderr: fmt.Sprintf("todos[%d].status %q invalid (use pending, in_progress, or completed)", i, it.Status)}, nil
		}
		cleaned = append(cleaned, TodoItem{Text: text, Status: status})
	}

	t.mu.Lock()
	t.items = cleaned
	cb := t.onUpdate
	cp := make([]TodoItem, len(cleaned))
	copy(cp, cleaned)
	t.mu.Unlock()

	if cb != nil {
		if err := cb(cp); err != nil {
			return core.CellResult{OK: false, Stderr: fmt.Sprintf("todo update callback failed: %v", err)}, nil
		}
	}
	if len(cleaned) == 0 {
		return core.CellResult{OK: true, Stdout: "Cleared todo list."}, nil
	}
	return core.CellResult{OK: true, Stdout: fmt.Sprintf("Updated %d todo item(s).", len(cleaned))}, nil
}
