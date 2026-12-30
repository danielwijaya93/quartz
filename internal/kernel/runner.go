package kernel

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	// DefaultCellTimeout is the default execution timeout for a Python cell.
	DefaultCellTimeout = 60 * time.Second
	// DefaultBashTimeout is the default execution timeout for a host bash command.
	DefaultBashTimeout = 120 * time.Second
	// DefaultMaxOutputBytes is the default bounded tail size per stream (64 KiB).
	DefaultMaxOutputBytes = 64 * 1024
)

// RunnerConfig configures an ephemeral on-demand Runner.
// Runner spawns zero background processes at rest (0 MB idle RAM).
type RunnerConfig struct {
	CWD            string
	ScratchDir     string
	PythonCmd      []string // defaults to ["python3"]; can be ["uv", "run", "python"]
	SessionID      string
	BridgeSock     string // optional Unix socket path for Go↔Python RPC bridge
	MaxOutputBytes int    // defaults to 64 KiB
	Env            []string
}

// ExecOptions configures a single ExecCell invocation.
type ExecOptions struct {
	CWD            string
	ScratchDir     string
	Timeout        time.Duration
	MaxOutputBytes int
	Env            []string
}

// ImageOutput holds an image emitted by view_image() during a Python cell.
type ImageOutput struct {
	MimeType   string `json:"mime_type"`
	DataBase64 string `json:"data_b64"`
	Label      string `json:"label"`
}

// ExecResult holds the outcome and bounded output of a cell or bash execution.
type ExecResult struct {
	OK          bool          `json:"ok"`
	ExitCode    int           `json:"exit_code"`
	Stdout      string        `json:"stdout"`
	Stderr      string        `json:"stderr"`
	TimedOut    bool          `json:"timed_out"`
	Truncated   bool          `json:"truncated"`
	Duration    time.Duration `json:"duration"`
	Attachments []string      `json:"attachments,omitempty"`
	Images      []ImageOutput `json:"images,omitempty"`
}

// FormatForModel formats execution output concisely for an LLM tool result.
func (r *ExecResult) FormatForModel() string {
	var parts []string
	if r.Stdout != "" {
		parts = append(parts, strings.TrimRight(r.Stdout, "\n"))
	}
	if r.Stderr != "" {
		parts = append(parts, "[stderr]\n"+strings.TrimRight(r.Stderr, "\n"))
	}
	if r.TimedOut {
		parts = append(parts, fmt.Sprintf("[timed out after %s]", r.Duration.Round(time.Millisecond)))
	}
	if len(parts) == 0 {
		if r.OK {
			return "(ok, no output)"
		}
		return fmt.Sprintf("(exit code %d, no output)", r.ExitCode)
	}
	return strings.Join(parts, "\n")
}

// Runner executes stateless Python cells and host bash commands ephemerally on demand.
// Every call spawns a fresh subprocess in its own process group and reaps it before
// returning, keeping idle kernel RAM at 0 MB.
type Runner struct {
	cfg RunnerConfig
}

// NewRunner returns a stateless Runner using cfg. No processes are started.
func NewRunner(cfg RunnerConfig) *Runner {
	if cfg.MaxOutputBytes <= 0 {
		cfg.MaxOutputBytes = DefaultMaxOutputBytes
	}
	if len(cfg.PythonCmd) == 0 {
		cfg.PythonCmd = []string{"python3"}
	}
	return &Runner{cfg: cfg}
}

// ExecCell spawns a fresh Python process, feeds code on stdin, enforces timeout
// (killing the entire process group on expiry/cancellation), captures bounded
// stdout/stderr tails, and cleanly reaps the child before returning.
func (r *Runner) ExecCell(ctx context.Context, code string, opts ExecOptions) (*ExecResult, error) {
	timeout := opts.Timeout
	if timeout <= 0 {
		timeout = DefaultCellTimeout
	}
	maxBytes := opts.MaxOutputBytes
	if maxBytes <= 0 {
		maxBytes = r.cfg.MaxOutputBytes
	}
	cwd := opts.CWD
	if cwd == "" {
		cwd = r.cfg.CWD
	}
	scratchDir := opts.ScratchDir
	if scratchDir == "" {
		scratchDir = r.cfg.ScratchDir
	}

	helpersRoot, err := EnsureHelpersDir()
	if err != nil {
		return nil, err
	}

	sidecarDir, err := os.MkdirTemp(resolveTempDir(), "quartz-cell-sidecar-*")
	if err != nil {
		return nil, fmt.Errorf("kernel: create sidecar dir: %w", err)
	}
	defer os.RemoveAll(sidecarDir)

	attachFile := filepath.Join(sidecarDir, "attach.jsonl")
	imageFile := filepath.Join(sidecarDir, "images.jsonl")

	argv := append([]string(nil), r.cfg.PythonCmd...)
	argv = append(argv, "-")

	env := r.buildEnv(scratchDir, opts.Env)
	env = prependPythonPath(env, helpersRoot)
	env = append(env,
		"PYTHONUNBUFFERED=1",
		"QUARTZ_CELL_ATTACH_FILE="+attachFile,
		"QUARTZ_CELL_IMAGE_FILE="+imageFile,
	)
	if r.cfg.BridgeSock != "" {
		env = append(env, "QUARTZ_BRIDGE_SOCK="+r.cfg.BridgeSock)
	}

	script := buildCellScript(code)
	res, err := r.runSubprocess(ctx, argv, strings.NewReader(script), cwd, env, timeout, maxBytes)
	if err != nil {
		return nil, err
	}
	res.Attachments, err = readAttachmentSidecar(attachFile)
	if err != nil {
		res.Stderr = appendSidecarWarning(res.Stderr, "attachment sidecar read error: "+err.Error())
	}
	res.Images, err = readImageSidecar(imageFile)
	if err != nil {
		res.Stderr = appendSidecarWarning(res.Stderr, "image sidecar read error: "+err.Error())
	}
	return res, nil
}

func appendSidecarWarning(stderr, msg string) string {
	if stderr == "" {
		return "[kernel warning] " + msg
	}
	return strings.TrimRight(stderr, "\n") + "\n[kernel warning] " + msg
}

func resolveTempDir() string {
	if td := strings.TrimSpace(os.Getenv("TMPDIR")); td != "" {
		if info, err := os.Stat(td); err == nil && info.IsDir() {
			return td
		}
	}
	if prefix := strings.TrimSpace(os.Getenv("PREFIX")); prefix != "" {
		cand := filepath.Join(prefix, "tmp")
		if info, err := os.Stat(cand); err == nil && info.IsDir() {
			return cand
		}
	}
	const termuxTmp = "/data/data/com.termux/files/usr/tmp"
	if info, err := os.Stat(termuxTmp); err == nil && info.IsDir() {
		return termuxTmp
	}
	return os.TempDir()
}

func readAttachmentSidecar(path string) ([]string, error) {
	f, err := os.Open(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	defer f.Close()

	var out []string
	scanner := bufio.NewScanner(f)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var entry struct {
			Path string `json:"path"`
		}
		if err := json.Unmarshal([]byte(line), &entry); err == nil && entry.Path != "" {
			out = append(out, entry.Path)
		}
	}
	if err := scanner.Err(); err != nil {
		return out, err
	}
	return out, nil
}

func readImageSidecar(path string) ([]ImageOutput, error) {
	f, err := os.Open(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	defer f.Close()

	var out []ImageOutput
	scanner := bufio.NewScanner(f)
	scanner.Buffer(make([]byte, 0, 64*1024), 32*1024*1024)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var img ImageOutput
		if err := json.Unmarshal([]byte(line), &img); err == nil && img.DataBase64 != "" {
			out = append(out, img)
		}
	}
	if err := scanner.Err(); err != nil {
		return out, err
	}
	return out, nil
}

// ExecBash runs a shell command in its own process group with timeout kill and
// bounded stdout/stderr tail capture.
func (r *Runner) ExecBash(ctx context.Context, command, cwd string, timeout time.Duration) (*ExecResult, error) {
	if timeout <= 0 {
		timeout = DefaultBashTimeout
	}
	if cwd == "" {
		cwd = r.cfg.CWD
	}
	shell := "bash"
	if _, err := exec.LookPath("bash"); err != nil {
		shell = "sh"
	}
	argv := []string{shell, "-c", command}
	env := r.buildEnv(r.cfg.ScratchDir, nil)
	return r.runSubprocess(ctx, argv, nil, cwd, env, timeout, r.cfg.MaxOutputBytes)
}

func (r *Runner) buildEnv(scratchDir string, extra []string) []string {
	env := append([]string(nil), os.Environ()...)
	if scratchDir != "" {
		env = append(env, "QUARTZ_SCRATCH_DIR="+scratchDir)
	}
	if r.cfg.SessionID != "" {
		env = append(env, "QUARTZ_SESSION_ID="+r.cfg.SessionID)
	}
	env = append(env, r.cfg.Env...)
	env = append(env, extra...)
	return env
}

func (r *Runner) runSubprocess(
	ctx context.Context,
	argv []string,
	stdin *strings.Reader,
	cwd string,
	env []string,
	timeout time.Duration,
	maxBytes int,
) (*ExecResult, error) {
	if len(argv) == 0 {
		return nil, errors.New("kernel: empty command")
	}

	execCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	cmd := exec.CommandContext(execCtx, argv[0], argv[1:]...)
	if cwd != "" {
		cmd.Dir = cwd
	}
	cmd.Env = env
	if stdin != nil {
		cmd.Stdin = stdin
	}
	stdoutBuf := newTailBuffer(maxBytes)
	stderrBuf := newTailBuffer(maxBytes)
	cmd.Stdout = stdoutBuf
	cmd.Stderr = stderrBuf
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.WaitDelay = 2 * time.Second
	cmd.Cancel = func() error {
		if cmd.Process == nil {
			return os.ErrProcessDone
		}
		killProcessGroup(cmd.Process.Pid)
		return nil
	}

	start := time.Now()
	waitErr := cmd.Run()
	duration := time.Since(start)
	timedOut := errors.Is(execCtx.Err(), context.DeadlineExceeded)
	if waitErr != nil && !timedOut && cmd.Process == nil {
		return nil, fmt.Errorf("kernel: start %s: %w", argv[0], waitErr)
	}

	exitCode := 0
	if waitErr != nil {
		var exitErr *exec.ExitError
		if errors.As(waitErr, &exitErr) {
			exitCode = exitErr.ExitCode()
		} else {
			exitCode = -1
		}
	}

	stdoutStr, stdoutTrunc := stdoutBuf.StringAndTruncated()
	stderrStr, stderrTrunc := stderrBuf.StringAndTruncated()

	return &ExecResult{
		OK:        waitErr == nil && !timedOut && exitCode == 0,
		ExitCode:  exitCode,
		Stdout:    stdoutStr,
		Stderr:    stderrStr,
		TimedOut:  timedOut,
		Truncated: stdoutTrunc || stderrTrunc,
		Duration:  duration,
	}, nil
}

func killProcessGroup(pid int) {
	if pid <= 0 {
		return
	}
	// Negative PID targets the entire process group created via Setpgid.
	_ = syscall.Kill(-pid, syscall.SIGKILL)
	_ = syscall.Kill(pid, syscall.SIGKILL)
}

// tailBuffer is a goroutine-safe bounded ring-like writer retaining the last max bytes.
type tailBuffer struct {
	mu        sync.Mutex
	max       int
	buf       bytes.Buffer
	truncated bool
}

func newTailBuffer(maxBytes int) *tailBuffer {
	if maxBytes <= 0 {
		maxBytes = DefaultMaxOutputBytes
	}
	return &tailBuffer{max: maxBytes}
}

func (t *tailBuffer) Write(p []byte) (int, error) {
	t.mu.Lock()
	defer t.mu.Unlock()
	total := len(p)
	if total >= t.max {
		t.buf.Reset()
		t.buf.Write(p[total-t.max:])
		t.truncated = true
		return total, nil
	}
	if t.buf.Len()+total > t.max {
		drop := t.buf.Len() + total - t.max
		rem := append([]byte(nil), t.buf.Bytes()[drop:]...)
		t.buf.Reset()
		t.buf.Write(rem)
		t.truncated = true
	}
	t.buf.Write(p)
	return total, nil
}

func (t *tailBuffer) StringAndTruncated() (string, bool) {
	t.mu.Lock()
	defer t.mu.Unlock()
	b := t.buf.Bytes()
	if t.truncated {
		// Advance past any leading UTF-8 continuation bytes so we never split a rune.
		i := 0
		for i < len(b) && (b[i]&0xC0) == 0x80 {
			i++
		}
		b = b[i:]
	}
	return string(b), t.truncated
}
