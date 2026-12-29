package background

import (
	"context"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"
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
