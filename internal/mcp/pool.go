package mcp

import (
	"context"
	"errors"
	"fmt"
	"log"
	"sort"
	"strings"
	"sync"
)

// Pool lazily manages MCP Client connections keyed by server name.
type Pool struct {
	configs map[string]ServerConfig

	mu      sync.Mutex
	clients map[string]*Client
	closed  bool
}

// NewPool creates a new lazy connection Pool from the given server configs.
func NewPool(configs map[string]ServerConfig) *Pool {
	copied := make(map[string]ServerConfig, len(configs))
	for name, cfg := range configs {
		if cfg.Name == "" {
			cfg.Name = name
		}
		copied[name] = cfg
	}
	return &Pool{
		configs: copied,
		clients: make(map[string]*Client),
	}
}

func (p *Pool) sortedServerNames() []string {
	names := make([]string, 0, len(p.configs))
	for name := range p.configs {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}

func (p *Pool) getOrConnect(ctx context.Context, serverName string) (*Client, error) {
	p.mu.Lock()
	if p.closed {
		p.mu.Unlock()
		return nil, fmt.Errorf("mcp pool is closed")
	}
	cfg, ok := p.configs[serverName]
	if !ok {
		p.mu.Unlock()
		return nil, fmt.Errorf("unknown mcp server %q", serverName)
	}
	if cfg.Disabled {
		p.mu.Unlock()
		return nil, fmt.Errorf("mcp server %q is disabled", serverName)
	}
	if c, exists := p.clients[serverName]; exists {
		p.mu.Unlock()
		return c, nil
	}
	p.mu.Unlock()

	client, err := NewClient(cfg)
	if err != nil {
		return nil, err
	}
	if err := client.Connect(ctx); err != nil {
		_ = client.Close()
		return nil, err
	}

	p.mu.Lock()
	if p.closed {
		p.mu.Unlock()
		_ = client.Close()
		return nil, fmt.Errorf("mcp pool is closed")
	}
	if existing, exists := p.clients[serverName]; exists {
		p.mu.Unlock()
		_ = client.Close()
		return existing, nil
	}
	p.clients[serverName] = client
	p.mu.Unlock()
	return client, nil
}

func (p *Pool) dropClient(serverName string, target *Client) {
	p.mu.Lock()
	cur, ok := p.clients[serverName]
	if !ok || (target != nil && cur != target) {
		p.mu.Unlock()
		return
	}
	delete(p.clients, serverName)
	p.mu.Unlock()
	_ = cur.Close()
}

// ListAllTools discovers tools from all enabled servers in the pool.
// Failing or offline servers are logged and skipped so one unhealthy server
// does not fail the entire turn.
func (p *Pool) ListAllTools(ctx context.Context) ([]ToolSpec, error) {
	var all []ToolSpec
	for _, name := range p.sortedServerNames() {
		cfg := p.configs[name]
		if cfg.Disabled {
			continue
		}
		client, err := p.getOrConnect(ctx, name)
		if err != nil {
			log.Printf("mcp: skipping offline server %q: %v", name, err)
			continue
		}
		tools, err := client.ListTools(ctx)
		if err != nil {
			log.Printf("mcp: failed to list tools for server %q: %v", name, err)
			if !IsRPCError(err) {
				p.dropClient(name, client)
			}
			continue
		}
		all = append(all, tools...)
	}
	return all, nil
}

// CallTool calls a tool on the named MCP server, lazily connecting if needed.
func (p *Pool) CallTool(ctx context.Context, serverName, toolName string, args map[string]any) (CallResult, error) {
	client, err := p.getOrConnect(ctx, serverName)
	if err != nil {
		return CallResult{}, err
	}
	res, err := client.CallTool(ctx, toolName, args)
	if err != nil && !IsRPCError(err) {
		p.dropClient(serverName, client)
	}
	return res, err
}

// FormatToolsSummary formats a concise, deterministic list of MCP tools for prompt injection.
func FormatToolsSummary(tools []ToolSpec) string {
	if len(tools) == 0 {
		return ""
	}
	var b strings.Builder
	for i, t := range tools {
		if i > 0 {
			b.WriteByte('\n')
		}
		b.WriteString("- ")
		b.WriteString(t.Server)
		b.WriteByte('.')
		b.WriteString(t.Name)
		desc := strings.TrimSpace(strings.ReplaceAll(t.Description, "\n", " "))
		if desc != "" {
			if len(desc) > 120 {
				desc = desc[:117] + "..."
			}
			b.WriteString(": ")
			b.WriteString(desc)
		}
	}
	return b.String()
}

// Close closes all active MCP client connections in the pool.
func (p *Pool) Close() error {
	p.mu.Lock()
	if p.closed {
		p.mu.Unlock()
		return nil
	}
	p.closed = true
	clients := make([]*Client, 0, len(p.clients))
	for _, c := range p.clients {
		clients = append(clients, c)
	}
	p.clients = make(map[string]*Client)
	p.mu.Unlock()

	var (
		wg   sync.WaitGroup
		mu   sync.Mutex
		errs []error
	)
	for _, c := range clients {
		wg.Add(1)
		go func(cl *Client) {
			defer wg.Done()
			if err := cl.Close(); err != nil {
				mu.Lock()
				errs = append(errs, err)
				mu.Unlock()
			}
		}(c)
	}
	wg.Wait()
	return errors.Join(errs...)
}
