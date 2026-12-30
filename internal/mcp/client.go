package mcp

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

const (
	// ProtocolVersion is the MCP protocol version advertised during initialize.
	ProtocolVersion = "2024-11-05"

	maxScannerBuffer = 16 * 1024 * 1024 // 16 MiB
	maxStderrTail    = 4096
	closeGracePeriod = 250 * time.Millisecond
)

// ToolSpec describes a tool discovered from an MCP server.
type ToolSpec struct {
	Server      string         `json:"server"`
	Name        string         `json:"name"`
	Description string         `json:"description,omitempty"`
	InputSchema map[string]any `json:"inputSchema,omitempty"`
}

// CallResult represents the unwrapped result of an MCP tools/call request.
type CallResult struct {
	Text       string           `json:"text"`
	IsError    bool             `json:"isError"`
	RawContent []map[string]any `json:"rawContent,omitempty"`
}

type rpcRequest struct {
	JSONRPC string `json:"jsonrpc"`
	ID      *int64 `json:"id,omitempty"`
	Method  string `json:"method"`
	Params  any    `json:"params,omitempty"`
}

type rpcError struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
	Data    any    `json:"data,omitempty"`
}

func (e *rpcError) Error() string {
	if e == nil {
		return ""
	}
	return fmt.Sprintf("mcp rpc error %d: %s", e.Code, e.Message)
}

type rpcResponse struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id,omitempty"`
	Result  json.RawMessage `json:"result,omitempty"`
	Error   *rpcError       `json:"error,omitempty"`
}

// Client speaks MCP over either stdio (subprocess) or Streamable HTTP.
type Client struct {
	cfg    ServerConfig
	nextID atomic.Int64

	mu          sync.Mutex
	initialized bool
	closed      bool

	// stdio fields
	cmd     *exec.Cmd
	stdin   io.WriteCloser
	scanner *bufio.Scanner
	stderr  *tailBuffer
	waitCh  chan error

	// http fields
	httpClient *http.Client
	sessionID  string
}

type tailBuffer struct {
	mu  sync.Mutex
	buf []byte
	max int
}

func newTailBuffer(max int) *tailBuffer {
	return &tailBuffer{max: max}
}

func (t *tailBuffer) Write(p []byte) (int, error) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.buf = append(t.buf, p...)
	if len(t.buf) > t.max {
		t.buf = append([]byte(nil), t.buf[len(t.buf)-t.max:]...)
	}
	return len(p), nil
}

func (t *tailBuffer) String() string {
	t.mu.Lock()
	defer t.mu.Unlock()
	return strings.TrimSpace(string(t.buf))
}

// NewClient constructs a lazy MCP client for the given ServerConfig.
// Call Connect (or ListTools / CallTool) to establish the session.
func NewClient(cfg ServerConfig) (*Client, error) {
	transport := normalizeTransport(cfg.Transport, cfg.URL, cfg.Command)
	if transport == "" {
		return nil, fmt.Errorf("mcp server %q: missing command or url", cfg.Name)
	}
	cfg.Transport = transport
	if cfg.TimeoutS <= 0 {
		cfg.TimeoutS = DefaultTimeoutS
	}
	c := &Client{cfg: cfg}
	if transport == "http" {
		c.httpClient = &http.Client{}
	}
	return c, nil
}

func (c *Client) withTimeout(ctx context.Context) (context.Context, context.CancelFunc) {
	if _, hasDeadline := ctx.Deadline(); hasDeadline {
		return ctx, func() {}
	}
	return context.WithTimeout(ctx, time.Duration(c.cfg.TimeoutS)*time.Second)
}

// Connect starts the transport (if needed) and performs the MCP initialize handshake.
func (c *Client) Connect(ctx context.Context) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.connectLocked(ctx)
}

func (c *Client) connectLocked(ctx context.Context) error {
	if c.closed {
		return fmt.Errorf("mcp client %q is closed", c.cfg.Name)
	}
	if c.initialized {
		return nil
	}

	ctx, cancel := c.withTimeout(ctx)
	defer cancel()

	if c.cfg.Transport == "stdio" {
		if err := c.startStdioLocked(); err != nil {
			return err
		}
	}

	initParams := map[string]any{
		"protocolVersion": ProtocolVersion,
		"capabilities":    map[string]any{},
		"clientInfo": map[string]any{
			"name":    "quartz",
			"version": "0.1.0",
		},
	}

	if _, err := c.callLocked(ctx, "initialize", initParams); err != nil {
		if c.cfg.Transport == "stdio" {
			_ = c.closeStdioLocked()
		}
		return fmt.Errorf("mcp server %q initialize: %w", c.cfg.Name, err)
	}

	if err := c.notifyLocked(ctx, "notifications/initialized", map[string]any{}); err != nil {
		if c.cfg.Transport == "stdio" {
			_ = c.closeStdioLocked()
		}
		return fmt.Errorf("mcp server %q notifications/initialized: %w", c.cfg.Name, err)
	}

	c.initialized = true
	return nil
}

func (c *Client) startStdioLocked() error {
	if c.cfg.Command == "" {
		return fmt.Errorf("mcp server %q: empty command", c.cfg.Name)
	}
	cmd := exec.Command(c.cfg.Command, c.cfg.Args...)
	if c.cfg.Cwd != "" {
		cmd.Dir = c.cfg.Cwd
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}

	if len(c.cfg.Env) > 0 {
		env := os.Environ()
		for k, v := range c.cfg.Env {
			env = append(env, k+"="+v)
		}
		cmd.Env = env
	}

	stdin, err := cmd.StdinPipe()
	if err != nil {
		return fmt.Errorf("mcp server %q stdin pipe: %w", c.cfg.Name, err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		_ = stdin.Close()
		return fmt.Errorf("mcp server %q stdout pipe: %w", c.cfg.Name, err)
	}
	stderr := newTailBuffer(maxStderrTail)
	cmd.Stderr = stderr

	if err := cmd.Start(); err != nil {
		_ = stdin.Close()
		_ = stdout.Close()
		return fmt.Errorf("mcp server %q start %q: %w", c.cfg.Name, c.cfg.Command, err)
	}

	scanner := bufio.NewScanner(stdout)
	scanner.Buffer(make([]byte, 64*1024), maxScannerBuffer)

	waitCh := make(chan error, 1)
	go func() {
		waitCh <- cmd.Wait()
	}()

	c.cmd = cmd
	c.stdin = stdin
	c.scanner = scanner
	c.stderr = stderr
	c.waitCh = waitCh
	return nil
}

func (c *Client) callLocked(ctx context.Context, method string, params any) (json.RawMessage, error) {
	id := c.nextID.Add(1)
	req := rpcRequest{
		JSONRPC: "2.0",
		ID:      &id,
		Method:  method,
		Params:  params,
	}
	switch c.cfg.Transport {
	case "stdio":
		return c.callStdioLocked(ctx, req)
	case "http":
		return c.callHTTPLocked(ctx, req)
	default:
		return nil, fmt.Errorf("unsupported transport %q", c.cfg.Transport)
	}
}

func (c *Client) notifyLocked(ctx context.Context, method string, params any) error {
	req := rpcRequest{
		JSONRPC: "2.0",
		Method:  method,
		Params:  params,
	}
	switch c.cfg.Transport {
	case "stdio":
		return c.writeStdioLocked(req)
	case "http":
		return c.notifyHTTPLocked(ctx, req)
	default:
		return fmt.Errorf("unsupported transport %q", c.cfg.Transport)
	}
}

func (c *Client) writeStdioLocked(req rpcRequest) error {
	if c.stdin == nil {
		return fmt.Errorf("mcp server %q stdin closed", c.cfg.Name)
	}
	payload, err := json.Marshal(req)
	if err != nil {
		return err
	}
	payload = append(payload, '\n')
	if _, err := c.stdin.Write(payload); err != nil {
		return c.annotateStderr(fmt.Errorf("write json-rpc: %w", err))
	}
	return nil
}

func (c *Client) callStdioLocked(ctx context.Context, req rpcRequest) (json.RawMessage, error) {
	if err := c.writeStdioLocked(req); err != nil {
		return nil, err
	}

	wantID := *req.ID
	type scanResult struct {
		line []byte
		err  error
		ok   bool
	}

	for {
		resCh := make(chan scanResult, 1)
		scanner := c.scanner
		go func() {
			if scanner.Scan() {
				b := make([]byte, len(scanner.Bytes()))
				copy(b, scanner.Bytes())
				resCh <- scanResult{line: b, ok: true}
				return
			}
			resCh <- scanResult{err: scanner.Err(), ok: false}
		}()

		var sr scanResult
		select {
		case <-ctx.Done():
			// Abort pending scan by tearing down the subprocess on timeout/cancel.
			err := c.annotateStderr(ctx.Err())
			_ = c.closeStdioLocked()
			select {
			case <-resCh:
			case <-time.After(1 * time.Second):
			}
			return nil, err
		case sr = <-resCh:
		}

		if !sr.ok {
			var err error
			if sr.err != nil {
				err = c.annotateStderr(fmt.Errorf("read stdout: %w", sr.err))
			} else {
				err = c.annotateStderr(io.EOF)
			}
			_ = c.closeStdioLocked()
			return nil, err
		}

		trimmed := bytes.TrimSpace(sr.line)
		if len(trimmed) == 0 {
			continue
		}

		var resp rpcResponse
		if err := json.Unmarshal(trimmed, &resp); err != nil {
			// Skip non-JSON diagnostic noise emitted on stdout by some servers.
			continue
		}
		if !idMatches(resp.ID, wantID) {
			// Server-initiated notification or unrelated message.
			continue
		}
		if resp.Error != nil {
			return nil, resp.Error
		}
		return resp.Result, nil
	}
}

func (c *Client) annotateStderr(err error) error {
	if err == nil || c.stderr == nil {
		return err
	}
	if tail := c.stderr.String(); tail != "" {
		return fmt.Errorf("%w (stderr: %s)", err, tail)
	}
	return err
}

func (c *Client) newHTTPRequest(ctx context.Context, method string, body []byte, sessionID string) (*http.Request, error) {
	var reader io.Reader
	if body != nil {
		reader = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.cfg.URL, reader)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Accept", "application/json, text/event-stream")
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	for k, v := range c.cfg.Headers {
		req.Header.Set(k, v)
	}
	if sessionID != "" {
		req.Header.Set("Mcp-Session-Id", sessionID)
	}
	return req, nil
}

func (c *Client) captureSessionID(resp *http.Response) {
	if sid := strings.TrimSpace(resp.Header.Get("Mcp-Session-Id")); sid != "" {
		c.sessionID = sid
	}
}

func (c *Client) notifyHTTPLocked(ctx context.Context, req rpcRequest) error {
	sid := c.sessionID
	httpClient := c.httpClient
	c.mu.Unlock()
	err := c.doNotifyHTTP(ctx, httpClient, sid, req)
	c.mu.Lock()
	return err
}

func (c *Client) doNotifyHTTP(ctx context.Context, httpClient *http.Client, sessionID string, req rpcRequest) error {
	body, err := json.Marshal(req)
	if err != nil {
		return err
	}
	httpReq, err := c.newHTTPRequest(ctx, http.MethodPost, body, sessionID)
	if err != nil {
		return err
	}
	httpResp, err := httpClient.Do(httpReq)
	if err != nil {
		return err
	}
	defer httpResp.Body.Close()
	c.mu.Lock()
	c.captureSessionID(httpResp)
	c.mu.Unlock()
	_, _ = io.Copy(io.Discard, io.LimitReader(httpResp.Body, maxStderrTail))

	if httpResp.StatusCode < 200 || httpResp.StatusCode >= 300 {
		return fmt.Errorf("http %d", httpResp.StatusCode)
	}
	return nil
}

func (c *Client) callHTTPLocked(ctx context.Context, req rpcRequest) (json.RawMessage, error) {
	sid := c.sessionID
	httpClient := c.httpClient
	c.mu.Unlock()
	res, err := c.doCallHTTP(ctx, httpClient, sid, req)
	c.mu.Lock()
	return res, err
}

func (c *Client) doCallHTTP(ctx context.Context, httpClient *http.Client, sessionID string, req rpcRequest) (json.RawMessage, error) {
	body, err := json.Marshal(req)
	if err != nil {
		return nil, err
	}
	httpReq, err := c.newHTTPRequest(ctx, http.MethodPost, body, sessionID)
	if err != nil {
		return nil, err
	}
	httpResp, err := httpClient.Do(httpReq)
	if err != nil {
		return nil, err
	}
	defer httpResp.Body.Close()
	c.mu.Lock()
	c.captureSessionID(httpResp)
	c.mu.Unlock()

	if httpResp.StatusCode < 200 || httpResp.StatusCode >= 300 {
		errBody, _ := io.ReadAll(io.LimitReader(httpResp.Body, maxStderrTail))
		msg := strings.TrimSpace(string(errBody))
		if msg != "" {
			return nil, fmt.Errorf("http %d: %s", httpResp.StatusCode, msg)
		}
		return nil, fmt.Errorf("http %d", httpResp.StatusCode)
	}

	ct := strings.ToLower(httpResp.Header.Get("Content-Type"))
	wantID := *req.ID

	if strings.Contains(ct, "text/event-stream") {
		return parseSSEResponse(httpResp.Body, wantID)
	}

	respBody, err := io.ReadAll(io.LimitReader(httpResp.Body, maxScannerBuffer+1))
	if err != nil {
		return nil, fmt.Errorf("read http body: %w", err)
	}
	if len(respBody) > maxScannerBuffer {
		return nil, fmt.Errorf("http response exceeded %d bytes", maxScannerBuffer)
	}
	var rpcResp rpcResponse
	if err := json.Unmarshal(respBody, &rpcResp); err != nil {
		return nil, fmt.Errorf("decode json-rpc response: %w", err)
	}
	if rpcResp.Error != nil {
		return nil, rpcResp.Error
	}
	return rpcResp.Result, nil
}

func parseSSEResponse(r io.Reader, wantID int64) (json.RawMessage, error) {
	scanner := bufio.NewScanner(r)
	scanner.Buffer(make([]byte, 64*1024), maxScannerBuffer)

	var dataLines []string
	flush := func() (json.RawMessage, bool, error) {
		if len(dataLines) == 0 {
			return nil, false, nil
		}
		payload := strings.Join(dataLines, "\n")
		dataLines = dataLines[:0]

		var rpcResp rpcResponse
		if err := json.Unmarshal([]byte(payload), &rpcResp); err != nil {
			return nil, false, nil
		}
		if !idMatches(rpcResp.ID, wantID) {
			return nil, false, nil
		}
		if rpcResp.Error != nil {
			return nil, true, rpcResp.Error
		}
		return rpcResp.Result, true, nil
	}

	for scanner.Scan() {
		line := scanner.Text()
		if line == "" {
			if res, matched, err := flush(); matched {
				return res, err
			}
			continue
		}
		if strings.HasPrefix(line, ":") {
			continue
		}
		if strings.HasPrefix(line, "data:") {
			val := strings.TrimPrefix(line, "data:")
			val = strings.TrimPrefix(val, " ")
			dataLines = append(dataLines, val)
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, fmt.Errorf("read sse stream: %w", err)
	}
	if res, matched, err := flush(); matched {
		return res, err
	}
	return nil, fmt.Errorf("sse stream ended without matching response for id %d", wantID)
}

func idMatches(raw json.RawMessage, want int64) bool {
	if len(raw) == 0 {
		return false
	}
	var num int64
	if err := json.Unmarshal(raw, &num); err == nil {
		return num == want
	}
	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		return s == fmt.Sprintf("%d", want)
	}
	return false
}

// ListTools queries tools/list (following nextCursor pagination if present).
func (c *Client) ListTools(ctx context.Context) ([]ToolSpec, error) {
	c.mu.Lock()
	defer c.mu.Unlock()

	if err := c.connectLocked(ctx); err != nil {
		return nil, err
	}

	ctx, cancel := c.withTimeout(ctx)
	defer cancel()

	var all []ToolSpec
	var cursor string
	for {
		var params map[string]any
		if cursor != "" {
			params = map[string]any{"cursor": cursor}
		} else {
			params = map[string]any{}
		}
		raw, err := c.callLocked(ctx, "tools/list", params)
		if err != nil {
			return nil, fmt.Errorf("mcp server %q tools/list: %w", c.cfg.Name, err)
		}
		var page struct {
			Tools []struct {
				Name        string         `json:"name"`
				Description string         `json:"description"`
				InputSchema map[string]any `json:"inputSchema"`
			} `json:"tools"`
			NextCursor string `json:"nextCursor"`
		}
		if err := json.Unmarshal(raw, &page); err != nil {
			return nil, fmt.Errorf("mcp server %q decode tools/list: %w", c.cfg.Name, err)
		}
		for _, t := range page.Tools {
			all = append(all, ToolSpec{
				Server:      c.cfg.Name,
				Name:        t.Name,
				Description: t.Description,
				InputSchema: t.InputSchema,
			})
		}
		if page.NextCursor == "" {
			break
		}
		cursor = page.NextCursor
	}
	return all, nil
}

// CallTool invokes tools/call on the MCP server and returns the unwrapped CallResult.
func (c *Client) CallTool(ctx context.Context, name string, args map[string]any) (CallResult, error) {
	c.mu.Lock()
	defer c.mu.Unlock()

	if err := c.connectLocked(ctx); err != nil {
		return CallResult{}, err
	}

	ctx, cancel := c.withTimeout(ctx)
	defer cancel()

	if args == nil {
		args = map[string]any{}
	}
	params := map[string]any{
		"name":      name,
		"arguments": args,
	}
	raw, err := c.callLocked(ctx, "tools/call", params)
	if err != nil {
		return CallResult{}, fmt.Errorf("mcp %s.%s: %w", c.cfg.Name, name, err)
	}
	return unwrapCallResult(raw)
}

func unwrapCallResult(raw json.RawMessage) (CallResult, error) {
	var payload struct {
		Content           []map[string]any `json:"content"`
		IsError           bool             `json:"isError"`
		StructuredContent any              `json:"structuredContent"`
	}
	if err := json.Unmarshal(raw, &payload); err != nil {
		return CallResult{}, fmt.Errorf("decode tools/call result: %w", err)
	}

	var texts []string
	for _, item := range payload.Content {
		if t, _ := item["type"].(string); t == "text" {
			if s, ok := item["text"].(string); ok {
				texts = append(texts, s)
			}
		}
	}

	text := strings.Join(texts, "\n")
	if text == "" && payload.StructuredContent != nil {
		if b, err := json.Marshal(payload.StructuredContent); err == nil {
			text = string(b)
		}
	}

	return CallResult{
		Text:       text,
		IsError:    payload.IsError,
		RawContent: payload.Content,
	}, nil
}

func (c *Client) closeStdioLocked() error {
	var errs []error
	if c.stdin != nil {
		_ = c.stdin.Close()
		c.stdin = nil
	}
	if c.cmd != nil && c.cmd.Process != nil {
		pid := c.cmd.Process.Pid
		// Kill the entire process group and fallback to the direct PID.
		_ = syscall.Kill(-pid, syscall.SIGTERM)
		_ = syscall.Kill(pid, syscall.SIGTERM)
		select {
		case <-c.waitCh:
		case <-time.After(closeGracePeriod):
			_ = syscall.Kill(-pid, syscall.SIGKILL)
			_ = syscall.Kill(pid, syscall.SIGKILL)
			if c.waitCh != nil {
				select {
				case <-c.waitCh:
				case <-time.After(1 * time.Second):
				}
			}
		}
	}
	c.cmd = nil
	c.scanner = nil
	c.waitCh = nil
	c.initialized = false
	return errors.Join(errs...)
}

// Close tears down the underlying transport and releases resources.
func (c *Client) Close() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed {
		return nil
	}
	c.closed = true

	if c.cfg.Transport == "stdio" {
		return c.closeStdioLocked()
	}

	if c.cfg.Transport == "http" {
		sid := c.sessionID
		httpClient := c.httpClient
		c.initialized = false
		c.mu.Unlock()
		if sid != "" && httpClient != nil {
			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			if req, reqErr := c.newHTTPRequest(ctx, http.MethodDelete, nil, sid); reqErr == nil {
				if resp, doErr := httpClient.Do(req); doErr == nil {
					_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 512))
					_ = resp.Body.Close()
				}
			}
		}
		if httpClient != nil {
			httpClient.CloseIdleConnections()
		}
		c.mu.Lock()
		return nil
	}
	return nil
}

// IsRPCError reports whether err wraps an MCP JSON-RPC application error
// (as opposed to a transport failure).
func IsRPCError(err error) bool {
	var re *rpcError
	return errors.As(err, &re)
}
