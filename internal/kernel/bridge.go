package kernel

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/danielwijaya93/quartz/internal/background"
	"github.com/danielwijaya93/quartz/internal/mcp"
)

// BridgeConfig configures a per-session Go↔Python Unix-socket RPC bridge.
type BridgeConfig struct {
	CWD        string
	Runner     *Runner
	Background *background.Manager
	Cron       *background.CronManager
	MCP        *mcp.Pool
	OnTodo     func(todos []map[string]any) (string, error)
}

// Bridge exposes Go-owned async/stateful services (background bash jobs, cron
// schedules, MCP pool, todo updates) to ephemeral stateless Python cells over a
// local 0600 Unix domain socket.
type Bridge struct {
	cfg      BridgeConfig
	sockPath string
	dir      string
	ln       net.Listener
	wg       sync.WaitGroup
	closeMu  sync.Mutex
	closed   bool
}

type bridgeReq struct {
	Method string         `json:"method"`
	Params map[string]any `json:"params,omitempty"`
}

type bridgeResp struct {
	OK     bool   `json:"ok"`
	Result any    `json:"result,omitempty"`
	Error  string `json:"error,omitempty"`
}

// NewBridge starts a Unix-socket RPC bridge in a private temp directory.
func NewBridge(cfg BridgeConfig) (*Bridge, error) {
	dir, err := os.MkdirTemp(resolveTempDir(), "quartz-bridge-*")
	if err != nil {
		return nil, fmt.Errorf("kernel: create bridge dir: %w", err)
	}
	_ = os.Chmod(dir, 0o700)
	sockPath := filepath.Join(dir, "rpc.sock")
	ln, err := net.Listen("unix", sockPath)
	if err != nil {
		_ = os.RemoveAll(dir)
		return nil, fmt.Errorf("kernel: listen bridge socket: %w", err)
	}
	_ = os.Chmod(sockPath, 0o600)

	b := &Bridge{
		cfg:      cfg,
		sockPath: sockPath,
		dir:      dir,
		ln:       ln,
	}
	b.wg.Add(1)
	go b.acceptLoop()
	return b, nil
}

// SocketPath returns the Unix socket path to export as QUARTZ_BRIDGE_SOCK.
func (b *Bridge) SocketPath() string {
	if b == nil {
		return ""
	}
	return b.sockPath
}

// Close shuts down the listener and removes the socket directory.
func (b *Bridge) Close() {
	if b == nil {
		return
	}
	b.closeMu.Lock()
	if b.closed {
		b.closeMu.Unlock()
		return
	}
	b.closed = true
	_ = b.ln.Close()
	b.closeMu.Unlock()
	b.wg.Wait()
	_ = os.RemoveAll(b.dir)
}

func (b *Bridge) acceptLoop() {
	defer b.wg.Done()
	for {
		conn, err := b.ln.Accept()
		if err != nil {
			return
		}
		b.wg.Add(1)
		go func(c net.Conn) {
			defer b.wg.Done()
			defer c.Close()
			b.handleConn(c)
		}(conn)
	}
}

func (b *Bridge) handleConn(conn net.Conn) {
	scanner := bufio.NewScanner(conn)
	scanner.Buffer(make([]byte, 0, 64*1024), 16*1024*1024)
	enc := json.NewEncoder(conn)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var req bridgeReq
		if err := json.Unmarshal([]byte(line), &req); err != nil {
			_ = enc.Encode(bridgeResp{OK: false, Error: "invalid json: " + err.Error()})
			continue
		}
		resp := b.dispatch(req)
		if err := enc.Encode(resp); err != nil {
			return
		}
	}
}

func (b *Bridge) dispatch(req bridgeReq) bridgeResp {
	ctx := context.Background()
	switch req.Method {
	case "bash":
		return b.handleBash(ctx, req.Params)
	case "bash_jobs":
		return b.handleBashJobs()
	case "job_output":
		return b.handleJobOutput(req.Params)
	case "wait_job":
		return b.handleWaitJob(ctx, req.Params)
	case "kill_job":
		return b.handleKillJob(req.Params)
	case "cron":
		return b.handleCron(req.Params)
	case "cron_list":
		return b.handleCronList()
	case "cron_cancel":
		return b.handleCronCancel(req.Params)
	case "mcp_list":
		return b.handleMCPList(ctx)
	case "mcp_call":
		return b.handleMCPCall(ctx, req.Params)
	case "update_todo":
		return b.handleUpdateTodo(req.Params)
	default:
		return bridgeResp{OK: false, Error: fmt.Sprintf("unknown bridge method %q", req.Method)}
	}
}

func (b *Bridge) handleBash(ctx context.Context, p map[string]any) bridgeResp {
	cmdStr, _ := p["command"].(string)
	if strings.TrimSpace(cmdStr) == "" {
		return bridgeResp{OK: false, Error: "bash requires non-empty 'command'"}
	}
	cwd, _ := p["cwd"].(string)
	if strings.TrimSpace(cwd) == "" {
		cwd = b.cfg.CWD
	}
	bg, _ := p["background"].(bool)
	detach, _ := p["detach"].(bool)
	if bg || detach {
		if b.cfg.Background == nil {
			return bridgeResp{OK: false, Error: "background job manager not configured"}
		}
		job, err := b.cfg.Background.Start(context.Background(), cmdStr, cwd)
		if err != nil {
			return bridgeResp{OK: false, Error: err.Error()}
		}
		return bridgeResp{
			OK: true,
			Result: map[string]any{
				"background": true,
				"id":         job.ID,
				"pid":        job.PID,
				"status":     job.Status,
				"command":    job.Command,
			},
		}
	}

	timeout := DefaultBashTimeout
	if secs, ok := asFloat(p["timeout"]); ok && secs > 0 {
		timeout = time.Duration(secs * float64(time.Second))
	}
	runner := b.cfg.Runner
	if runner == nil {
		runner = NewRunner(RunnerConfig{CWD: cwd})
	}
	res, err := runner.ExecBash(ctx, cmdStr, cwd, timeout)
	if err != nil {
		return bridgeResp{OK: false, Error: err.Error()}
	}
	return bridgeResp{
		OK: true,
		Result: map[string]any{
			"background": false,
			"ok":         res.OK,
			"exit_code":  res.ExitCode,
			"stdout":     res.Stdout,
			"stderr":     res.Stderr,
			"timed_out":  res.TimedOut,
			"duration":   res.Duration.Seconds(),
		},
	}
}

func (b *Bridge) handleBashJobs() bridgeResp {
	if b.cfg.Background == nil {
		return bridgeResp{OK: true, Result: []any{}}
	}
	jobs := b.cfg.Background.List()
	out := make([]map[string]any, 0, len(jobs))
	for _, j := range jobs {
		out = append(out, map[string]any{
			"id":        j.ID,
			"pid":       j.PID,
			"status":    j.Status,
			"exit_code": j.ExitCode,
			"duration":  j.Duration.Seconds(),
			"command":   j.Command,
		})
	}
	return bridgeResp{OK: true, Result: out}
}

func (b *Bridge) handleJobOutput(p map[string]any) bridgeResp {
	if b.cfg.Background == nil {
		return bridgeResp{OK: false, Error: "background job manager not configured"}
	}
	id, _ := p["id"].(string)
	j, ok := b.cfg.Background.Get(id)
	if !ok {
		return bridgeResp{OK: false, Error: fmt.Sprintf("job %q not found", id)}
	}
	return bridgeResp{
		OK: true,
		Result: map[string]any{
			"id":        j.ID,
			"pid":       j.PID,
			"status":    j.Status,
			"exit_code": j.ExitCode,
			"tail":      j.Tail,
		},
	}
}

func (b *Bridge) handleWaitJob(ctx context.Context, p map[string]any) bridgeResp {
	if b.cfg.Background == nil {
		return bridgeResp{OK: false, Error: "background job manager not configured"}
	}
	id, _ := p["id"].(string)
	wctx := ctx
	var cancel context.CancelFunc
	if secs, ok := asFloat(p["timeout"]); ok && secs > 0 {
		wctx, cancel = context.WithTimeout(ctx, time.Duration(secs*float64(time.Second)))
		defer cancel()
	}
	for {
		j, ok := b.cfg.Background.Get(id)
		if !ok {
			return bridgeResp{OK: false, Error: fmt.Sprintf("job %q not found", id)}
		}
		if j.Status != background.StatusRunning {
			return bridgeResp{
				OK: true,
				Result: map[string]any{
					"id":        j.ID,
					"pid":       j.PID,
					"status":    j.Status,
					"exit_code": j.ExitCode,
					"duration":  j.Duration.Seconds(),
					"tail":      j.Tail,
				},
			}
		}
		select {
		case <-wctx.Done():
			return bridgeResp{OK: false, Error: wctx.Err().Error()}
		case <-time.After(50 * time.Millisecond):
		}
	}
}

func (b *Bridge) handleKillJob(p map[string]any) bridgeResp {
	if b.cfg.Background == nil {
		return bridgeResp{OK: false, Error: "background job manager not configured"}
	}
	id, _ := p["id"].(string)
	if err := b.cfg.Background.Kill(id); err != nil {
		return bridgeResp{OK: false, Error: err.Error()}
	}
	return bridgeResp{OK: true, Result: "killed " + id}
}

func (b *Bridge) handleCron(p map[string]any) bridgeResp {
	if b.cfg.Cron == nil {
		return bridgeResp{OK: false, Error: "cron scheduler not configured"}
	}
	sched, _ := p["schedule"].(string)
	prompt, _ := p["prompt"].(string)
	once, _ := p["once"].(bool)
	maxRuns := 0
	if v, ok := asFloat(p["max_runs"]); ok {
		maxRuns = int(v)
	}
	job, err := b.cfg.Cron.Start(sched, prompt, maxRuns, once)
	if err != nil {
		return bridgeResp{OK: false, Error: err.Error()}
	}
	return bridgeResp{OK: true, Result: job}
}

func (b *Bridge) handleCronList() bridgeResp {
	if b.cfg.Cron == nil {
		return bridgeResp{OK: true, Result: []any{}}
	}
	return bridgeResp{OK: true, Result: b.cfg.Cron.List()}
}

func (b *Bridge) handleCronCancel(p map[string]any) bridgeResp {
	if b.cfg.Cron == nil {
		return bridgeResp{OK: false, Error: "cron scheduler not configured"}
	}
	id, _ := p["id"].(string)
	if err := b.cfg.Cron.Cancel(id); err != nil {
		return bridgeResp{OK: false, Error: err.Error()}
	}
	return bridgeResp{OK: true, Result: "cancelled " + id}
}

func (b *Bridge) handleMCPList(ctx context.Context) bridgeResp {
	if b.cfg.MCP == nil {
		return bridgeResp{OK: true, Result: []any{}}
	}
	specs, err := b.cfg.MCP.ListAllTools(ctx)
	if err != nil {
		return bridgeResp{OK: false, Error: err.Error()}
	}
	return bridgeResp{OK: true, Result: specs}
}

func (b *Bridge) handleMCPCall(ctx context.Context, p map[string]any) bridgeResp {
	if b.cfg.MCP == nil {
		return bridgeResp{OK: false, Error: "no MCP servers configured"}
	}
	server, _ := p["server"].(string)
	tool, _ := p["tool"].(string)
	args, _ := p["arguments"].(map[string]any)
	if args == nil {
		args = map[string]any{}
	}
	res, err := b.cfg.MCP.CallTool(ctx, server, tool, args)
	if err != nil {
		return bridgeResp{OK: false, Error: err.Error()}
	}
	return bridgeResp{
		OK: true,
		Result: map[string]any{
			"text":     res.Text,
			"is_error": res.IsError,
		},
	}
}

func (b *Bridge) handleUpdateTodo(p map[string]any) bridgeResp {
	rawTodos, _ := p["todos"].([]any)
	todos := make([]map[string]any, 0, len(rawTodos))
	for _, item := range rawTodos {
		if m, ok := item.(map[string]any); ok {
			todos = append(todos, m)
		}
	}
	if b.cfg.OnTodo != nil {
		msg, err := b.cfg.OnTodo(todos)
		if err != nil {
			return bridgeResp{OK: false, Error: err.Error()}
		}
		return bridgeResp{OK: true, Result: msg}
	}
	return bridgeResp{OK: true, Result: fmt.Sprintf("updated %d todo(s)", len(todos))}
}

func asFloat(v any) (float64, bool) {
	switch n := v.(type) {
	case float64:
		return n, true
	case int:
		return float64(n), true
	default:
		return 0, false
	}
}
