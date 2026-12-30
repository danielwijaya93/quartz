// Package tools implements Quartz's Go-native core tools with zero external dependencies.
package tools

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/danielwijaya93/quartz/internal/background"
	"github.com/danielwijaya93/quartz/internal/core"
	"github.com/danielwijaya93/quartz/internal/kernel"
)

const (
	// DefaultTimeout is the default execution timeout for shell/python tools.
	DefaultTimeout = 120 * time.Second
	// DefaultMaxTimeout caps requested tool timeouts.
	DefaultMaxTimeout = 3600 * time.Second
)

// Tool is a single Go-native callable tool exposed to AgentLoop.
type Tool interface {
	Def() core.ToolDef
	ReadOnly() bool
	Execute(ctx context.Context, rawArgs string) (core.CellResult, error)
}

// Options configures the built-in tool set constructed by DefaultRegistry.
type Options struct {
	Cwd            string
	ScratchDir     string
	Kernel         *kernel.Runner
	Background     *background.Manager
	OnTodoUpdate   func(items []TodoItem) error
	DefaultTimeout time.Duration
	MaxTimeout     time.Duration
}

// Registry stores registered tools and dispatches calls by name.
type Registry struct {
	mu    sync.RWMutex
	order []string
	tools map[string]Tool
}

// NewRegistry returns an empty tool registry.
func NewRegistry() *Registry {
	return &Registry{
		tools: make(map[string]Tool),
	}
}

// Register adds or replaces a tool in the registry.
func (r *Registry) Register(t Tool) {
	if t == nil {
		return
	}
	name := t.Def().Function.Name
	if name == "" {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if _, exists := r.tools[name]; !exists {
		r.order = append(r.order, name)
	}
	r.tools[name] = t
}

// Defs returns OpenAI-compatible tool definitions in registration order.
func (r *Registry) Defs() []core.ToolDef {
	r.mu.RLock()
	defer r.mu.RUnlock()
	out := make([]core.ToolDef, 0, len(r.order))
	for _, name := range r.order {
		if t, ok := r.tools[name]; ok {
			out = append(out, t.Def())
		}
	}
	return out
}

// Has reports whether a tool with the given name is registered.
func (r *Registry) Has(name string) bool {
	r.mu.RLock()
	defer r.mu.RUnlock()
	_, ok := r.tools[name]
	return ok
}

// IsReadOnly reports whether the named tool is safe to run concurrently with other read-only tools.
func (r *Registry) IsReadOnly(name string) bool {
	r.mu.RLock()
	defer r.mu.RUnlock()
	t, ok := r.tools[name]
	return ok && t.ReadOnly()
}

// Execute invokes the named tool with raw JSON arguments.
// Returns core.ErrUnknownTool (wrapped) if the tool is not registered.
func (r *Registry) Execute(ctx context.Context, name, rawArgs string) (core.CellResult, error) {
	r.mu.RLock()
	t, ok := r.tools[name]
	r.mu.RUnlock()
	if !ok {
		return core.CellResult{}, fmt.Errorf("%w: %s", core.ErrUnknownTool, name)
	}
	trimmed := strings.TrimSpace(rawArgs)
	if trimmed == "" {
		trimmed = "{}"
	}
	return t.Execute(ctx, trimmed)
}

// DefaultRegistry builds a Registry wired with all built-in Go-native tools.
func DefaultRegistry(opts Options) *Registry {
	cwd := strings.TrimSpace(opts.Cwd)
	if cwd == "" {
		if wd, err := os.Getwd(); err == nil {
			cwd = wd
		}
	}
	if opts.DefaultTimeout <= 0 {
		opts.DefaultTimeout = DefaultTimeout
	}
	if opts.MaxTimeout <= 0 {
		opts.MaxTimeout = DefaultMaxTimeout
	}

	r := NewRegistry()
	r.Register(&readTool{cwd: cwd})
	r.Register(&editTool{cwd: cwd})
	r.Register(&writeTool{cwd: cwd})
	r.Register(&lsTool{cwd: cwd})
	r.Register(&findTool{cwd: cwd})
	r.Register(&rgTool{cwd: cwd})
	r.Register(&bashTool{
		cwd:            cwd,
		kernel:         opts.Kernel,
		bg:             opts.Background,
		defaultTimeout: opts.DefaultTimeout,
		maxTimeout:     opts.MaxTimeout,
	})
	r.Register(NewTodoTool(opts.OnTodoUpdate))
	r.Register(&attachFileTool{cwd: cwd})
	r.Register(&viewImageTool{cwd: cwd})
	r.Register(&pythonTool{
		cwd:            cwd,
		scratchDir:     opts.ScratchDir,
		kernel:         opts.Kernel,
		defaultTimeout: minDuration(opts.DefaultTimeout, kernel.DefaultCellTimeout),
		maxTimeout:     opts.MaxTimeout,
	})
	return r
}

func minDuration(a, b time.Duration) time.Duration {
	if a > 0 && a < b {
		return a
	}
	return b
}

// resolvePath expands leading "~" and resolves relative paths against cwd.
func resolvePath(path, cwd string) string {
	p := strings.TrimSpace(path)
	if p == "" {
		p = "."
	}
	if p == "~" || strings.HasPrefix(p, "~/") {
		if home, err := os.UserHomeDir(); err == nil && home != "" {
			if p == "~" {
				p = home
			} else {
				p = filepath.Join(home, p[2:])
			}
		}
	}
	if !filepath.IsAbs(p) && cwd != "" {
		p = filepath.Join(cwd, p)
	}
	return filepath.Clean(p)
}
