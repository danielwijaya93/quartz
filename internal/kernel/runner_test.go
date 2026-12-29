package kernel

import (
	"context"
	"strings"
	"testing"
	"time"
)

func TestExecCellBasicAndStateless(t *testing.T) {
	dir := t.TempDir()
	scratch := t.TempDir()
	runner := NewRunner(RunnerConfig{
		CWD:        dir,
		ScratchDir: scratch,
		SessionID:  "sess-test",
	})

	res, err := runner.ExecCell(context.Background(), `
import os, sys
x = 42
print("cwd=" + os.getcwd())
print("scratch=" + os.environ.get("QUARTZ_SCRATCH_DIR", ""))
print("session=" + os.environ.get("QUARTZ_SESSION_ID", ""))
print("err-line", file=sys.stderr)
`, ExecOptions{Timeout: 10 * time.Second})
	if err != nil {
		t.Fatalf("ExecCell: %v", err)
	}
	if !res.OK || res.ExitCode != 0 || res.TimedOut {
		t.Fatalf("expected OK result, got %+v", res)
	}
	if !strings.Contains(res.Stdout, "scratch="+scratch) {
		t.Fatalf("expected QUARTZ_SCRATCH_DIR=%s in stdout: %q", scratch, res.Stdout)
	}
	if !strings.Contains(res.Stdout, "session=sess-test") {
		t.Fatalf("expected QUARTZ_SESSION_ID in stdout: %q", res.Stdout)
	}
	if !strings.Contains(res.Stderr, "err-line") {
		t.Fatalf("expected stderr line, got %q", res.Stderr)
	}

	// Verify ephemeral statelessness: x from previous cell must not exist.
	res2, err := runner.ExecCell(context.Background(), `print(x)`, ExecOptions{Timeout: 10 * time.Second})
	if err != nil {
		t.Fatalf("ExecCell 2: %v", err)
	}
	if res2.OK || !strings.Contains(res2.Stderr, "NameError") {
		t.Fatalf("expected NameError in fresh ephemeral process, got %+v", res2)
	}
}

func TestExecCellTimeoutKillsProcessGroup(t *testing.T) {
	runner := NewRunner(RunnerConfig{CWD: t.TempDir()})
	start := time.Now()
	res, err := runner.ExecCell(context.Background(), `
import subprocess, time
subprocess.Popen(["sleep", "30"])
print("started", flush=True)
time.sleep(30)
`, ExecOptions{Timeout: 250 * time.Millisecond})
	elapsed := time.Since(start)
	if err != nil {
		t.Fatalf("ExecCell timeout: %v", err)
	}
	if res.OK || !res.TimedOut {
		t.Fatalf("expected TimedOut=true and OK=false, got %+v", res)
	}
	if elapsed > 3*time.Second {
		t.Fatalf("timeout kill took too long: %s", elapsed)
	}
	if !strings.Contains(res.Stdout, "started") {
		t.Fatalf("expected partial stdout before kill, got %q", res.Stdout)
	}
}

func TestExecCellBoundedOutputTail(t *testing.T) {
	runner := NewRunner(RunnerConfig{CWD: t.TempDir(), MaxOutputBytes: 1024})
	res, err := runner.ExecCell(context.Background(), `
print("A" * 5000 + "TAIL_MARKER")
`, ExecOptions{Timeout: 10 * time.Second})
	if err != nil {
		t.Fatalf("ExecCell bounded: %v", err)
	}
	if !res.OK {
		t.Fatalf("expected OK, got %+v", res)
	}
	if !res.Truncated {
		t.Fatal("expected Truncated=true for oversized output")
	}
	if len(res.Stdout) > 1024 {
		t.Fatalf("expected stdout <= 1024 bytes, got %d", len(res.Stdout))
	}
	if !strings.Contains(res.Stdout, "TAIL_MARKER") {
		t.Fatalf("expected tail marker preserved, got %q", res.Stdout)
	}
}

func TestExecBash(t *testing.T) {
	dir := t.TempDir()
	runner := NewRunner(RunnerConfig{CWD: dir})

	res, err := runner.ExecBash(context.Background(), "echo hello && pwd", dir, 5*time.Second)
	if err != nil {
		t.Fatalf("ExecBash: %v", err)
	}
	if !res.OK || !strings.Contains(res.Stdout, "hello") {
		t.Fatalf("unexpected bash result: %+v", res)
	}

	resFail, err := runner.ExecBash(context.Background(), "echo oops >&2; exit 7", dir, 5*time.Second)
	if err != nil {
		t.Fatalf("ExecBash nonzero: %v", err)
	}
	if resFail.OK || resFail.ExitCode != 7 || !strings.Contains(resFail.Stderr, "oops") {
		t.Fatalf("unexpected nonzero result: %+v", resFail)
	}

	start := time.Now()
	resTO, err := runner.ExecBash(context.Background(), "sleep 30", dir, 200*time.Millisecond)
	if err != nil {
		t.Fatalf("ExecBash timeout: %v", err)
	}
	if resTO.OK || !resTO.TimedOut || time.Since(start) > 3*time.Second {
		t.Fatalf("unexpected timeout result: %+v (elapsed %s)", resTO, time.Since(start))
	}
}
