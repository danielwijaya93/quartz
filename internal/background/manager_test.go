package background

import (
	"context"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"
	"unicode/utf8"
)

func TestManagerLifecycleAndOnComplete(t *testing.T) {
	m := NewManager()
	defer m.Close()

	var mu sync.Mutex
	var completed []*Job
	doneCh := make(chan struct{}, 2)
	m.OnComplete = func(j *Job) {
		mu.Lock()
		completed = append(completed, j)
		mu.Unlock()
		doneCh <- struct{}{}
	}

	j, err := m.Start(context.Background(), "echo hello && echo world >&2", t.TempDir())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if j.ID == "" || j.PID <= 0 {
		t.Fatalf("expected valid ID and PID, got %+v", j)
	}

	select {
	case <-doneCh:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for OnComplete")
	}

	got, ok := m.Get(j.ID)
	if !ok {
		t.Fatalf("Get(%s) returned false", j.ID)
	}
	if got.Status != StatusCompleted || got.ExitCode != 0 {
		t.Fatalf("unexpected job status: %+v", got)
	}
	if !strings.Contains(got.Tail, "hello") || !strings.Contains(got.Tail, "world") {
		t.Fatalf("expected stdout+stderr in tail, got %q", got.Tail)
	}
	if m.RunningCount() != 0 {
		t.Fatalf("expected 0 running, got %d", m.RunningCount())
	}
	notice := got.FormatNotice()
	if !strings.Contains(notice, "[bash-done ") || !strings.Contains(notice, "exit:0") {
		t.Fatalf("unexpected notice: %q", notice)
	}

	mu.Lock()
	if len(completed) != 1 || completed[0].ID != j.ID {
		t.Fatalf("unexpected completed callback slice: %+v", completed)
	}
	mu.Unlock()
}

func TestManagerFailureAndBoundedTail(t *testing.T) {
	m := NewManager()
	m.MaxTailBytes = 32
	defer m.Close()

	doneCh := make(chan *Job, 1)
	m.OnComplete = func(j *Job) { doneCh <- j }

	_, err := m.Start(context.Background(), "printf '0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'; exit 7", "")
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	select {
	case res := <-doneCh:
		if res.Status != StatusFailed || res.ExitCode != 7 {
			t.Fatalf("expected failed/7, got %+v", res)
		}
		if len(res.Tail) != 32 {
			t.Fatalf("expected bounded tail of 32 bytes, got %d (%q)", len(res.Tail), res.Tail)
		}
		if !strings.HasSuffix(res.Tail, "XYZ") {
			t.Fatalf("expected trailing bytes preserved, got %q", res.Tail)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for job failure")
	}
}

func TestManagerKillProcessGroup(t *testing.T) {
	m := NewManager()
	defer m.Close()

	doneCh := make(chan *Job, 1)
	m.OnComplete = func(j *Job) { doneCh <- j }

	j, err := m.Start(context.Background(), "sleep 30 & wait", "")
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if m.RunningCount() != 1 {
		t.Fatalf("expected 1 running job, got %d", m.RunningCount())
	}

	if err := m.Kill(j.ID); err != nil {
		t.Fatalf("Kill: %v", err)
	}

	select {
	case res := <-doneCh:
		if res.Status != StatusKilled {
			t.Fatalf("expected killed, got %+v", res)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for killed job")
	}

	if err := m.Kill("nonexistent"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("expected ErrNotFound, got %v", err)
	}
	if len(m.List()) != 1 {
		t.Fatalf("expected 1 job in List(), got %d", len(m.List()))
	}
}

func TestManagerCloseKillsRunningAndBlocksStart(t *testing.T) {
	m := NewManager()
	doneCh := make(chan *Job, 1)
	m.OnComplete = func(j *Job) { doneCh <- j }

	if _, err := m.Start(context.Background(), "sleep 30", ""); err != nil {
		t.Fatalf("Start: %v", err)
	}
	m.Close()

	select {
	case res := <-doneCh:
		if res.Status != StatusKilled {
			t.Fatalf("expected killed on Close, got %+v", res)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("Close returned before job completed callback")
	}

	if _, err := m.Start(context.Background(), "echo nope", ""); !errors.Is(err, ErrClosed) {
		t.Fatalf("expected ErrClosed after Close, got %v", err)
	}
}

func TestStartCanceledContext(t *testing.T) {
	m := NewManager()
	defer m.Close()

	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := m.Start(ctx, "echo should-not-run", ""); !errors.Is(err, context.Canceled) {
		t.Fatalf("expected context.Canceled, got %v", err)
	}
}

func TestTailBufferUTF8Safe(t *testing.T) {
	tb := newTailBuffer(5)
	// "é" is 2 bytes (0xC3 0xA9), "中" is 3 bytes (0xE4 0xB8 0xAD).
	// Writing "abé中" (7 bytes) keeps last 5 bytes: [0xA9, 0xE4, 0xB8, 0xAD]...
	// Wait: "a" (1) + "b" (1) + "é" (2) + "中" (3) = 7 bytes; last 5 = [0xC3, 0xA9, 0xE4, 0xB8, 0xAD] (valid).
	// Writing "ééé" (6 bytes) keeps last 5 bytes: [0xA9, 0xC3, 0xA9, 0xC3, 0xA9].
	_, _ = tb.Write([]byte("ééé"))
	got := tb.String()
	if !utf8.ValidString(got) {
		t.Fatalf("expected valid UTF-8, got %q (%x)", got, []byte(got))
	}
	if got != "éé" {
		t.Fatalf("expected %q, got %q", "éé", got)
	}
}

func TestManagerPrunesCompletedJobs(t *testing.T) {
	m := NewManager()
	m.MaxCompletedJobs = 3
	defer m.Close()

	doneCh := make(chan struct{}, 10)
	m.OnComplete = func(_ *Job) { doneCh <- struct{}{} }

	for i := 0; i < 6; i++ {
		if _, err := m.Start(context.Background(), "echo ok", ""); err != nil {
			t.Fatalf("Start %d: %v", i, err)
		}
	}
	for i := 0; i < 6; i++ {
		select {
		case <-doneCh:
		case <-time.After(5 * time.Second):
			t.Fatalf("timed out waiting for job %d", i)
		}
	}
	jobs := m.List()
	if len(jobs) != 3 {
		t.Fatalf("expected 3 retained completed jobs, got %d", len(jobs))
	}
}
