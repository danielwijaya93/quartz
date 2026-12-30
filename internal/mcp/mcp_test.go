package mcp

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// TestMain intercepts GO_WANT_FAKE_MCP=1 to run a tiny stdio MCP server inside the test binary.
func TestMain(m *testing.M) {
	if os.Getenv("GO_WANT_FAKE_MCP") == "1" {
		runFakeStdioMCPServer()
		return
	}
	os.Exit(m.Run())
}

func runFakeStdioMCPServer() {
	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 64*1024), 16*1024*1024)
	enc := json.NewEncoder(os.Stdout)

	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var req struct {
			JSONRPC string         `json:"jsonrpc"`
			ID      any            `json:"id"`
			Method  string         `json:"method"`
			Params  map[string]any `json:"params"`
		}
		if err := json.Unmarshal([]byte(line), &req); err != nil {
			continue
		}
		switch req.Method {
		case "initialize":
			_ = enc.Encode(map[string]any{
				"jsonrpc": "2.0",
				"id":      req.ID,
				"result": map[string]any{
					"protocolVersion": ProtocolVersion,
					"capabilities":    map[string]any{"tools": map[string]any{}},
					"serverInfo":      map[string]any{"name": "fake-stdio", "version": "1.0.0"},
				},
			})
		case "notifications/initialized":
			// No response for notifications.
		case "tools/list":
			// Emit a server notification before the actual response to verify ID matching.
			_ = enc.Encode(map[string]any{
				"jsonrpc": "2.0",
				"method":  "notifications/progress",
				"params":  map[string]any{"progress": 1},
			})
			_ = enc.Encode(map[string]any{
				"jsonrpc": "2.0",
				"id":      req.ID,
				"result": map[string]any{
					"tools": []map[string]any{
						{
							"name":        "echo",
							"description": "Echo input text back",
							"inputSchema": map[string]any{
								"type": "object",
								"properties": map[string]any{
									"text": map[string]any{"type": "string"},
								},
							},
						},
					},
				},
			})
		case "tools/call":
			name, _ := req.Params["name"].(string)
			args, _ := req.Params["arguments"].(map[string]any)
			if name == "echo" {
				text, _ := args["text"].(string)
				_ = enc.Encode(map[string]any{
					"jsonrpc": "2.0",
					"id":      req.ID,
					"result": map[string]any{
						"content": []map[string]any{
							{"type": "text", "text": "stdio:" + text},
						},
						"isError": false,
					},
				})
			} else if name == "fail" {
				_ = enc.Encode(map[string]any{
					"jsonrpc": "2.0",
					"id":      req.ID,
					"result": map[string]any{
						"content": []map[string]any{
							{"type": "text", "text": "boom"},
						},
						"isError": true,
					},
				})
			} else {
				_ = enc.Encode(map[string]any{
					"jsonrpc": "2.0",
					"id":      req.ID,
					"error": map[string]any{
						"code":    -32601,
						"message": "unknown tool: " + name,
					},
				})
			}
		}
	}
}

func TestLoadConfig(t *testing.T) {
	t.Setenv("TEST_MCP_TOKEN", "secret-123")
	t.Setenv("TEST_MCP_CMD", "/usr/bin/fake")

	homeDir := t.TempDir()
	cwdDir := t.TempDir()

	globalDir := filepath.Join(homeDir, ".quartz")
	projDir := filepath.Join(cwdDir, ".quartz")
	if err := os.MkdirAll(globalDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(projDir, 0o755); err != nil {
		t.Fatal(err)
	}

	globalJSON := `{
		"mcpServers": {
			"local": {
				"command": "${TEST_MCP_CMD}",
				"args": ["--flag", "${UNKNOWN_VAR}"],
				"env": {"TOKEN": "${TEST_MCP_TOKEN}"},
				"timeout": 15
			},
			"remote": {
				"url": "https://example.com/mcp",
				"headers": {"Authorization": "Bearer ${TEST_MCP_TOKEN}"}
			},
			"off_enabled": {
				"command": "node",
				"enabled": false
			},
			"off_disabled": {
				"url": "https://disabled.example.com/mcp",
				"disabled": true
			}
		}
	}`
	if err := os.WriteFile(filepath.Join(globalDir, "mcp.json"), []byte(globalJSON), 0o600); err != nil {
		t.Fatal(err)
	}

	projJSON := `{
		"mcpServers": {
			"remote": {
				"url": "https://override.example.com/mcp",
				"headers": {"X-Custom": "yes"}
			}
		}
	}`
	if err := os.WriteFile(filepath.Join(projDir, "mcp.json"), []byte(projJSON), 0o600); err != nil {
		t.Fatal(err)
	}

	cfgs, err := LoadConfig(homeDir, cwdDir)
	if err != nil {
		t.Fatalf("LoadConfig failed: %v", err)
	}
	if len(cfgs) != 4 {
		t.Fatalf("expected 4 servers, got %d", len(cfgs))
	}

	local := cfgs["local"]
	if local.Transport != "stdio" || local.Command != "/usr/bin/fake" || local.TimeoutS != 15 {
		t.Fatalf("unexpected local config: %+v", local)
	}
	if len(local.Args) != 2 || local.Args[1] != "${UNKNOWN_VAR}" {
		t.Fatalf("unexpected local args: %+v", local.Args)
	}
	if local.Env["TOKEN"] != "secret-123" {
		t.Fatalf("env var not expanded: %+v", local.Env)
	}

	remote := cfgs["remote"]
	if remote.Transport != "http" || remote.URL != "https://override.example.com/mcp" || remote.TimeoutS != DefaultTimeoutS {
		t.Fatalf("expected cwd override for remote, got %+v", remote)
	}
	if remote.Headers["X-Custom"] != "yes" {
		t.Fatalf("unexpected override headers: %+v", remote.Headers)
	}

	if !cfgs["off_enabled"].Disabled {
		t.Fatalf("expected off_enabled to be Disabled")
	}
	if !cfgs["off_disabled"].Disabled {
		t.Fatalf("expected off_disabled to be Disabled")
	}

	// Missing files should return empty map without error.
	empty, err := LoadConfig(t.TempDir(), t.TempDir())
	if err != nil || len(empty) != 0 {
		t.Fatalf("expected empty config with nil error, got %v, %v", empty, err)
	}
}

func fakeStdioConfig(name string) ServerConfig {
	return ServerConfig{
		Name:      name,
		Transport: "stdio",
		Command:   os.Args[0],
		Args:      []string{},
		Env:       map[string]string{"GO_WANT_FAKE_MCP": "1"},
		TimeoutS:  10,
	}
}

func TestStdioClient(t *testing.T) {
	c, err := NewClient(fakeStdioConfig("fake"))
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	defer c.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	tools, err := c.ListTools(ctx)
	if err != nil {
		t.Fatalf("ListTools: %v", err)
	}
	if len(tools) != 1 || tools[0].Name != "echo" || tools[0].Server != "fake" {
		t.Fatalf("unexpected tools: %+v", tools)
	}

	res, err := c.CallTool(ctx, "echo", map[string]any{"text": "hello"})
	if err != nil {
		t.Fatalf("CallTool echo: %v", err)
	}
	if res.IsError || res.Text != "stdio:hello" || len(res.RawContent) != 1 {
		t.Fatalf("unexpected echo result: %+v", res)
	}

	failRes, err := c.CallTool(ctx, "fail", nil)
	if err != nil {
		t.Fatalf("CallTool fail should return IsError result, got err: %v", err)
	}
	if !failRes.IsError || failRes.Text != "boom" {
		t.Fatalf("unexpected fail result: %+v", failRes)
	}

	if _, err := c.CallTool(ctx, "missing", nil); !IsRPCError(err) {
		t.Fatalf("expected RPC error for missing tool, got %v", err)
	}
}

func newFakeHTTPMCPServer(t *testing.T, useSSE bool, sawSession *atomic.Bool, sawDelete *atomic.Bool) *httptest.Server {
	t.Helper()
	const sid = "sess-42"
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodDelete {
			if r.Header.Get("Mcp-Session-Id") == sid {
				sawDelete.Store(true)
			}
			w.WriteHeader(http.StatusNoContent)
			return
		}
		if r.Header.Get("X-Test") != "ok" {
			http.Error(w, "missing header", http.StatusUnauthorized)
			return
		}
		var req struct {
			ID     any            `json:"id"`
			Method string         `json:"method"`
			Params map[string]any `json:"params"`
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		if r.Header.Get("Mcp-Session-Id") == sid {
			sawSession.Store(true)
		}
		w.Header().Set("Mcp-Session-Id", sid)

		if req.Method == "notifications/initialized" {
			w.WriteHeader(http.StatusAccepted)
			return
		}

		var resp map[string]any
		switch req.Method {
		case "initialize":
			resp = map[string]any{
				"jsonrpc": "2.0",
				"id":      req.ID,
				"result": map[string]any{
					"protocolVersion": ProtocolVersion,
					"capabilities":    map[string]any{"tools": map[string]any{}},
					"serverInfo":      map[string]any{"name": "fake-http", "version": "1.0.0"},
				},
			}
		case "tools/list":
			resp = map[string]any{
				"jsonrpc": "2.0",
				"id":      req.ID,
				"result": map[string]any{
					"tools": []map[string]any{
						{
							"name":        "greet",
							"description": "Greet a user over HTTP",
							"inputSchema": map[string]any{"type": "object"},
						},
					},
				},
			}
		case "tools/call":
			args, _ := req.Params["arguments"].(map[string]any)
			who, _ := args["name"].(string)
			resp = map[string]any{
				"jsonrpc": "2.0",
				"id":      req.ID,
				"result": map[string]any{
					"content": []map[string]any{
						{"type": "text", "text": "hi " + who},
					},
					"isError": false,
				},
			}
		default:
			resp = map[string]any{
				"jsonrpc": "2.0",
				"id":      req.ID,
				"error":   map[string]any{"code": -32601, "message": "unknown method"},
			}
		}

		if useSSE {
			w.Header().Set("Content-Type", "text/event-stream")
			// Send an unrelated notification event first.
			_, _ = fmt.Fprint(w, "event: message\ndata: {\"jsonrpc\":\"2.0\",\"method\":\"notifications/ping\"}\n\n")
			b, _ := json.Marshal(resp)
			_, _ = fmt.Fprintf(w, "event: message\ndata: %s\n\n", b)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(resp)
	}))
}

func TestHTTPClientJSON(t *testing.T) {
	var sawSession, sawDelete atomic.Bool
	srv := newFakeHTTPMCPServer(t, false, &sawSession, &sawDelete)
	defer srv.Close()

	c, err := NewClient(ServerConfig{
		Name:      "http-json",
		Transport: "http",
		URL:       srv.URL,
		Headers:   map[string]string{"X-Test": "ok"},
		TimeoutS:  5,
	})
	if err != nil {
		t.Fatal(err)
	}

	ctx := context.Background()
	tools, err := c.ListTools(ctx)
	if err != nil {
		t.Fatalf("ListTools: %v", err)
	}
	if len(tools) != 1 || tools[0].Name != "greet" {
		t.Fatalf("unexpected tools: %+v", tools)
	}

	res, err := c.CallTool(ctx, "greet", map[string]any{"name": "world"})
	if err != nil {
		t.Fatalf("CallTool: %v", err)
	}
	if res.Text != "hi world" || res.IsError {
		t.Fatalf("unexpected result: %+v", res)
	}
	if !sawSession.Load() {
		t.Fatalf("expected Mcp-Session-Id to be sent on follow-up requests")
	}
	if err := c.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}
	if !sawDelete.Load() {
		t.Fatalf("expected DELETE with Mcp-Session-Id on Close")
	}
}

func TestHTTPClientSSE(t *testing.T) {
	var sawSession, sawDelete atomic.Bool
	srv := newFakeHTTPMCPServer(t, true, &sawSession, &sawDelete)
	defer srv.Close()

	c, err := NewClient(ServerConfig{
		Name:      "http-sse",
		Transport: "http",
		URL:       srv.URL,
		Headers:   map[string]string{"X-Test": "ok"},
		TimeoutS:  5,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()

	ctx := context.Background()
	tools, err := c.ListTools(ctx)
	if err != nil {
		t.Fatalf("ListTools: %v", err)
	}
	if len(tools) != 1 || tools[0].Name != "greet" {
		t.Fatalf("unexpected tools: %+v", tools)
	}
	res, err := c.CallTool(ctx, "greet", map[string]any{"name": "sse"})
	if err != nil {
		t.Fatalf("CallTool: %v", err)
	}
	if res.Text != "hi sse" || !sawSession.Load() {
		t.Fatalf("unexpected sse result: %+v (sawSession=%v)", res, sawSession.Load())
	}
}

func TestPool(t *testing.T) {
	var sawSession, sawDelete atomic.Bool
	srv := newFakeHTTPMCPServer(t, false, &sawSession, &sawDelete)
	defer srv.Close()

	pool := NewPool(map[string]ServerConfig{
		"a-stdio": fakeStdioConfig("a-stdio"),
		"b-http": {
			Name:      "b-http",
			Transport: "http",
			URL:       srv.URL,
			Headers:   map[string]string{"X-Test": "ok"},
			TimeoutS:  5,
		},
		"c-offline": {
			Name:      "c-offline",
			Transport: "stdio",
			Command:   "/nonexistent/quartz-mcp-binary",
			TimeoutS:  2,
		},
		"d-disabled": {
			Name:      "d-disabled",
			Transport: "http",
			URL:       srv.URL,
			Disabled:  true,
		},
	})
	defer pool.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	tools, err := pool.ListAllTools(ctx)
	if err != nil {
		t.Fatalf("ListAllTools should skip offline server, got err: %v", err)
	}
	if len(tools) != 2 {
		t.Fatalf("expected 2 tools (stdio + http), got %d: %+v", len(tools), tools)
	}
	if tools[0].Server != "a-stdio" || tools[0].Name != "echo" {
		t.Fatalf("unexpected first tool: %+v", tools[0])
	}
	if tools[1].Server != "b-http" || tools[1].Name != "greet" {
		t.Fatalf("unexpected second tool: %+v", tools[1])
	}

	summary := FormatToolsSummary(tools)
	if !strings.Contains(summary, "a-stdio.echo") || !strings.Contains(summary, "b-http.greet") {
		t.Fatalf("unexpected summary: %q", summary)
	}
	if FormatToolsSummary(nil) != "" {
		t.Fatalf("expected empty summary for nil tools")
	}

	r1, err := pool.CallTool(ctx, "a-stdio", "echo", map[string]any{"text": "pool"})
	if err != nil || r1.Text != "stdio:pool" {
		t.Fatalf("pool CallTool stdio: %+v, err=%v", r1, err)
	}
	r2, err := pool.CallTool(ctx, "b-http", "greet", map[string]any{"name": "pool"})
	if err != nil || r2.Text != "hi pool" {
		t.Fatalf("pool CallTool http: %+v, err=%v", r2, err)
	}
	if _, err := pool.CallTool(ctx, "d-disabled", "greet", nil); err == nil {
		t.Fatalf("expected error calling disabled server")
	}
	if _, err := pool.CallTool(ctx, "unknown", "x", nil); err == nil {
		t.Fatalf("expected error calling unknown server")
	}
	if err := pool.Close(); err != nil {
		t.Fatalf("pool Close: %v", err)
	}
}

func TestPoolCallToolRetryOnEOF(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodDelete {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		var req struct {
			ID     any    `json:"id"`
			Method string `json:"method"`
		}
		_ = json.NewDecoder(r.Body).Decode(&req)
		if req.Method == "notifications/initialized" {
			w.WriteHeader(http.StatusAccepted)
			return
		}
		if req.Method == "initialize" {
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"jsonrpc": "2.0",
				"id":      req.ID,
				"result": map[string]any{
					"protocolVersion": ProtocolVersion,
					"capabilities":    map[string]any{},
					"serverInfo":      map[string]any{"name": "flaky", "version": "1"},
				},
			})
			return
		}
		if req.Method == "tools/call" {
			if calls.Add(1) == 1 {
				// Simulate sudden EOF on first tool call.
				hj, ok := w.(http.Hijacker)
				if ok {
					conn, _, err := hj.Hijack()
					if err == nil {
						_ = conn.Close()
						return
					}
				}
			}
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"jsonrpc": "2.0",
				"id":      req.ID,
				"result": map[string]any{
					"content": []map[string]any{{"type": "text", "text": "recovered"}},
				},
			})
		}
	}))
	defer srv.Close()

	pool := NewPool(map[string]ServerConfig{
		"flaky": {
			Name:      "flaky",
			Transport: "http",
			URL:       srv.URL,
			TimeoutS:  5,
		},
	})
	defer pool.Close()

	res, err := pool.CallTool(context.Background(), "flaky", "ping", nil)
	if err != nil {
		t.Fatalf("expected retry to succeed after EOF, got err: %v", err)
	}
	if res.Text != "recovered" {
		t.Fatalf("unexpected text: %q", res.Text)
	}
	if calls.Load() != 2 {
		t.Fatalf("expected 2 tool calls (1 EOF + 1 retry), got %d", calls.Load())
	}
}
