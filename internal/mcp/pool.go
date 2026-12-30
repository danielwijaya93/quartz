package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

const (
	defaultToolsCacheTTL    = 60 * time.Second
	defaultListServerTimout = 15 * time.Second
)

// Pool lazily manages MCP Client connections keyed by server name.
type Pool struct {
	configs map[string]ServerConfig

	mu          sync.Mutex
	clients     map[string]*Client
	toolsCache  []ToolSpec
	toolsCached time.Time
	cacheTTL    time.Duration
	closed      bool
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
		configs:  copied,
		clients:  make(map[string]*Client),
		cacheTTL: defaultToolsCacheTTL,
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

// ListAllTools discovers tools from all enabled servers in the pool in parallel
// with a per-server timeout and short TTL cache. Failing or offline servers are
// logged and skipped so one unhealthy server does not fail the entire turn.
func (p *Pool) ListAllTools(ctx context.Context) ([]ToolSpec, error) {
	p.mu.Lock()
	if p.cacheTTL > 0 && !p.toolsCached.IsZero() && time.Since(p.toolsCached) < p.cacheTTL {
		cached := make([]ToolSpec, len(p.toolsCache))
		copy(cached, p.toolsCache)
		p.mu.Unlock()
		return cached, nil
	}
	p.mu.Unlock()

	names := p.sortedServerNames()
	type serverResult struct {
		tools []ToolSpec
	}
	results := make([]serverResult, len(names))
	var wg sync.WaitGroup
	for idx, name := range names {
		cfg := p.configs[name]
		if cfg.Disabled {
			continue
		}
		wg.Add(1)
		go func(i int, srvName string, srvCfg ServerConfig) {
			defer wg.Done()
			timeout := defaultListServerTimout
			if srvCfg.TimeoutS > 0 && time.Duration(srvCfg.TimeoutS)*time.Second < timeout {
				timeout = time.Duration(srvCfg.TimeoutS) * time.Second
			}
			srvCtx, cancel := context.WithTimeout(ctx, timeout)
			defer cancel()

			client, err := p.getOrConnect(srvCtx, srvName)
			if err != nil {
				log.Printf("mcp: skipping offline server %q: %v", srvName, err)
				return
			}
			tools, err := client.ListTools(srvCtx)
			if err != nil {
				log.Printf("mcp: failed to list tools for server %q: %v", srvName, err)
				if !IsRPCError(err) {
					p.dropClient(srvName, client)
				}
				return
			}
			results[i].tools = tools
		}(idx, name, cfg)
	}
	wg.Wait()

	var all []ToolSpec
	for _, r := range results {
		all = append(all, r.tools...)
	}

	p.mu.Lock()
	p.toolsCache = make([]ToolSpec, len(all))
	copy(p.toolsCache, all)
	p.toolsCached = time.Now()
	p.mu.Unlock()

	writeMCPCacheFile(all)
	return all, nil
}

func writeMCPCacheFile(tools []ToolSpec) {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return
	}
	dir := filepath.Join(home, ".quartz")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return
	}
	payload := struct {
		UpdatedAt string     `json:"updated_at"`
		Tools     []ToolSpec `json:"tools"`
	}{
		UpdatedAt: time.Now().UTC().Format(time.RFC3339),
		Tools:     tools,
	}
	data, err := json.MarshalIndent(payload, "", "  ")
	if err != nil {
		return
	}
	tmp, err := os.CreateTemp(dir, ".mcp_cache.json.tmp-*")
	if err != nil {
		return
	}
	tmpName := tmp.Name()
	_ = tmp.Chmod(0o600)
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		_ = os.Remove(tmpName)
		return
	}
	if err := tmp.Close(); err != nil {
		_ = os.Remove(tmpName)
		return
	}
	_ = os.Rename(tmpName, filepath.Join(dir, "mcp_cache.json"))
}

// CallTool calls a tool on the named MCP server, lazily connecting if needed.
// On a non-RPC transport error (such as EOF or closed client), it drops the dead
// client and retries once if ctx is still active.
func (p *Pool) CallTool(ctx context.Context, serverName, toolName string, args map[string]any) (CallResult, error) {
	for attempt := 0; attempt < 2; attempt++ {
		client, err := p.getOrConnect(ctx, serverName)
		if err != nil {
			return CallResult{}, err
		}
		res, err := client.CallTool(ctx, toolName, args)
		if err == nil || IsRPCError(err) {
			return res, err
		}
		p.dropClient(serverName, client)
		if attempt == 0 && ctx.Err() == nil && isRetryableTransportError(err) {
			continue
		}
		return res, err
	}
	return CallResult{}, fmt.Errorf("mcp %s.%s: failed after retry", serverName, toolName)
}

func isRetryableTransportError(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, io.EOF) {
		return true
	}
	msg := strings.ToLower(err.Error())
	return strings.Contains(msg, "eof") || strings.Contains(msg, "client is closed") || strings.Contains(msg, "broken pipe") || strings.Contains(msg, "stdin closed")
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
			if utf8.RuneCountInString(desc) > 120 {
				n := 0
				for i := range desc {
					if n == 117 {
						desc = desc[:i] + "..."
						break
					}
					n++
				}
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
