package kernel

import (
	"context"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/danielwijaya93/quartz/internal/background"
)

func TestBridgeCodeModeSyncAsyncAndCron(t *testing.T) {
	dir := t.TempDir()

	var (
		mu      sync.Mutex
		notices []string
	)
	bgDone := make(chan string, 2)
	cronDone := make(chan string, 2)

	bgMgr := background.NewManager()
	bgMgr.OnComplete = func(j *background.Job) {
		n := j.FormatNotice()
		mu.Lock()
		notices = append(notices, n)
		mu.Unlock()
		bgDone <- n
	}
	defer bgMgr.Close()

	cronMgr := background.NewCronManager(func(ev background.CronEvent) {
		n := ev.FormatNotice()
		mu.Lock()
		notices = append(notices, n)
		mu.Unlock()
		cronDone <- n
	})
	defer cronMgr.Close()

	bridge, err := NewBridge(BridgeConfig{
		CWD:        dir,
		Background: bgMgr,
		Cron:       cronMgr,
	})
	if err != nil {
		t.Fatalf("NewBridge: %v", err)
	}
	defer bridge.Close()

	runner := NewRunner(RunnerConfig{
		CWD:        dir,
		BridgeSock: bridge.SocketPath(),
	})

	// 1. Chain write + read + sync bash + auto-print last expression in ONE cell.
	res, err := runner.ExecCell(context.Background(), `
write("hello.txt", "line1\nline2\n")
r = bash("cat hello.txt")
edit("hello.txt", [("line2", "line2-edited")])
read("hello.txt") + " | bash=" + r.stdout.strip().replace("\n", ",")
`, ExecOptions{CWD: dir, Timeout: 15 * time.Second})
	if err != nil {
		t.Fatalf("ExecCell chain: %v", err)
	}
	if !res.OK {
		t.Fatalf("ExecCell chain failed: stdout=%q stderr=%q", res.Stdout, res.Stderr)
	}
	if !strings.Contains(res.Stdout, "line2-edited") || !strings.Contains(res.Stdout, "bash=line1,line2") {
		t.Fatalf("unexpected chain output: %q", res.Stdout)
	}

	// 2. Non-blocking background bash + cron + top-level await in ONE cell.
	res2, err := runner.ExecCell(context.Background(), `
h = bash("sleep 0.05 && echo async-done", background=True)
c = cron("50ms", "check-status", once=True)
await asyncio.sleep(0.01)
f"bg={h.id} cron={c['id']}"
`, ExecOptions{CWD: dir, Timeout: 15 * time.Second})
	if err != nil {
		t.Fatalf("ExecCell async: %v", err)
	}
	if !res2.OK {
		t.Fatalf("ExecCell async failed: stdout=%q stderr=%q", res2.Stdout, res2.Stderr)
	}
	if !strings.Contains(res2.Stdout, "bg=1") || !strings.Contains(res2.Stdout, "cron=cron-") {
		t.Fatalf("unexpected async output: %q", res2.Stdout)
	}

	select {
	case n := <-bgDone:
		if !strings.Contains(n, "[bash-done") || !strings.Contains(n, "async-done") {
			t.Fatalf("unexpected bash-done notice: %q", n)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for [bash-done] notice")
	}

	select {
	case n := <-cronDone:
		if !strings.Contains(n, "[cron ") || !strings.Contains(n, "check-status") {
			t.Fatalf("unexpected cron notice: %q", n)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for [cron] notice")
	}
}
