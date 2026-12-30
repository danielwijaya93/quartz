// Package background manages detached bash commands spawned in their own
// process groups with bounded output tail capture and completion callbacks.
package background

import (
	"context"
	"errors"
	"fmt"
	"os/exec"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

// Job lifecycle status constants.
const (
	StatusRunning   = "running"
	StatusCompleted = "completed"
	StatusFailed    = "failed"
	StatusKilled    = "killed"
)

// DefaultMaxTailBytes is the default number of trailing bytes retained per job.
const DefaultMaxTailBytes = 64 * 1024

// DefaultMaxCompletedJobs is the default cap on retained completed jobs.
const DefaultMaxCompletedJobs = 100

// ErrClosed is returned when starting a job on a closed Manager.
var ErrClosed = errors.New("background: manager closed")

// ErrNotFound is returned when killing an unknown job ID.
var ErrNotFound = errors.New("background: job not found")

// Job is an immutable snapshot of a background bash job's state and tail output.
type Job struct {
	ID        string
	Command   string
	Cwd       string
	PID       int
	Status    string
	ExitCode  int
	StartedAt time.Time
	EndedAt   time.Time
	Duration  time.Duration
	Tail      string
}

// FormatNotice formats a completed job using Quartz's [bash-done ...] notice format.
func (j *Job) FormatNotice() string {
	dur := j.Duration.Round(10 * time.Millisecond).Seconds()
	header := fmt.Sprintf("[bash-done pid:%d exit:%d duration:%.2fs", j.PID, j.ExitCode, dur)
	if j.Status == StatusKilled {
		header += " killed:true"
	}
	header += "]"
	body := fmt.Sprintf("%s\ncommand: %s", header, j.Command)
	tail := strings.TrimRight(j.Tail, " \t\r\n")
	if tail != "" {
		body += "\ntail:\n" + tail
	}
	return body
}

// tailBuffer is a concurrency-safe bounded ring buffer keeping the last limit bytes.
type tailBuffer struct {
	mu    sync.Mutex
	limit int
	buf   []byte
}

func newTailBuffer(limit int) *tailBuffer {
	if limit <= 0 {
		limit = DefaultMaxTailBytes
	}
	return &tailBuffer{limit: limit}
}

func (t *tailBuffer) Write(p []byte) (int, error) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if len(p) >= t.limit {
		t.buf = append(t.buf[:0], p[len(p)-t.limit:]...)
		return len(p), nil
	}
	overflow := len(t.buf) + len(p) - t.limit
	if overflow > 0 {
		copy(t.buf, t.buf[overflow:])
		t.buf = t.buf[:len(t.buf)-overflow]
	}
	t.buf = append(t.buf, p...)
	return len(p), nil
}

func (t *tailBuffer) String() string {
	t.mu.Lock()
	defer t.mu.Unlock()
	b := t.buf
	// If truncation sliced into the middle of a multi-byte UTF-8 rune,
	// skip up to 3 leading continuation bytes (10xxxxxx).
	skipped := 0
	for len(b) > 0 && skipped < 3 && (b[0]&0xC0) == 0x80 {
		b = b[1:]
		skipped++
	}
	return string(b)
}

type jobEntry struct {
	job    Job
	tail   *tailBuffer
	cmd    *exec.Cmd
	killed bool
	done   chan struct{}
}

func (e *jobEntry) snapshot() *Job {
	cp := e.job
	cp.Tail = e.tail.String()
	if cp.Status == StatusRunning && !cp.StartedAt.IsZero() {
		cp.Duration = time.Since(cp.StartedAt)
	}
	return &cp
}

// Manager spawns, tracks, and terminates background bash jobs.
type Manager struct {
	// OnComplete, if non-nil, is invoked once per job after it exits.
	// It is called without holding the Manager's internal mutex.
	OnComplete func(*Job)
	// MaxTailBytes caps captured output per job; defaults to DefaultMaxTailBytes.
	MaxTailBytes int
	// MaxCompletedJobs caps retained completed jobs; defaults to DefaultMaxCompletedJobs.
	MaxCompletedJobs int

	mu     sync.Mutex
	jobs   map[string]*jobEntry
	order  []string
	nextID int
	closed bool
	wg     sync.WaitGroup
}

// NewManager constructs a new background job Manager.
func NewManager() *Manager {
	return &Manager{
		MaxTailBytes: DefaultMaxTailBytes,
		jobs:         make(map[string]*jobEntry),
	}
}

// Start launches command via `bash -c` in its own process group.
// If cwd is non-empty it is used as the working directory.
func (m *Manager) Start(ctx context.Context, command, cwd string) (*Job, error) {
	if strings.TrimSpace(command) == "" {
		return nil, errors.New("background: empty command")
	}
	if ctx != nil {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
	}

	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		return nil, ErrClosed
	}
	if m.jobs == nil {
		m.jobs = make(map[string]*jobEntry)
	}
	limit := m.MaxTailBytes
	if limit <= 0 {
		limit = DefaultMaxTailBytes
	}
	m.mu.Unlock()

	shell := "bash"
	if _, err := exec.LookPath(shell); err != nil {
		shell = "sh"
	}
	cmd := exec.Command(shell, "-c", command)
	if cwd != "" {
		cmd.Dir = cwd
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.WaitDelay = 2 * time.Second
	tail := newTailBuffer(limit)
	cmd.Stdout = tail
	cmd.Stderr = tail

	if err := cmd.Start(); err != nil {
		return nil, err
	}

	now := time.Now()
	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		killProcessGroup(cmd)
		_ = cmd.Wait()
		return nil, ErrClosed
	}
	m.nextID++
	id := strconv.Itoa(m.nextID)
	entry := &jobEntry{
		job: Job{
			ID:        id,
			Command:   command,
			Cwd:       cwd,
			PID:       cmd.Process.Pid,
			Status:    StatusRunning,
			StartedAt: now,
		},
		tail: tail,
		cmd:  cmd,
		done: make(chan struct{}),
	}
	m.jobs[id] = entry
	m.order = append(m.order, id)
	snap := entry.snapshot()
	m.wg.Add(1)
	m.mu.Unlock()

	if ctx != nil && ctx.Done() != nil {
		go func() {
			select {
			case <-ctx.Done():
				m.mu.Lock()
				if entry.job.Status == StatusRunning {
					entry.killed = true
					killProcessGroup(entry.cmd)
				}
				m.mu.Unlock()
			case <-entry.done:
			}
		}()
	}

	go m.waitJob(entry)
	return snap, nil
}

func (m *Manager) waitJob(entry *jobEntry) {
	defer m.wg.Done()
	err := entry.cmd.Wait()
	ended := time.Now()
	close(entry.done)

	exitCode := 0
	if err != nil {
		var exitErr *exec.ExitError
		if errors.As(err, &exitErr) {
			exitCode = exitErr.ExitCode()
		} else {
			exitCode = -1
		}
	}

	m.mu.Lock()
	entry.job.EndedAt = ended
	entry.job.Duration = ended.Sub(entry.job.StartedAt)
	entry.job.ExitCode = exitCode
	switch {
	case entry.killed:
		entry.job.Status = StatusKilled
	case exitCode == 0:
		entry.job.Status = StatusCompleted
	default:
		entry.job.Status = StatusFailed
	}
	snap := entry.snapshot()
	m.pruneCompletedLocked()
	cb := m.OnComplete
	m.mu.Unlock()

	if cb != nil {
		cb(snap)
	}
}

func (m *Manager) pruneCompletedLocked() {
	capCompleted := m.MaxCompletedJobs
	if capCompleted <= 0 {
		capCompleted = DefaultMaxCompletedJobs
	}
	completed := 0
	for _, id := range m.order {
		if entry, ok := m.jobs[id]; ok && entry.job.Status != StatusRunning {
			completed++
		}
	}
	if completed <= capCompleted {
		return
	}
	excess := completed - capCompleted
	kept := m.order[:0]
	for _, id := range m.order {
		entry, ok := m.jobs[id]
		if !ok {
			continue
		}
		if excess > 0 && entry.job.Status != StatusRunning {
			delete(m.jobs, id)
			excess--
			continue
		}
		kept = append(kept, id)
	}
	m.order = kept
}

// List returns snapshots of all tracked jobs in creation order (running first
// isn't forced; callers may sort/filter by Status).
func (m *Manager) List() []*Job {
	if m == nil {
		return nil
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make([]*Job, 0, len(m.order))
	for _, id := range m.order {
		if entry, ok := m.jobs[id]; ok {
			out = append(out, entry.snapshot())
		}
	}
	return out
}

// Get returns a snapshot of the job with the given ID, if present.
func (m *Manager) Get(id string) (*Job, bool) {
	if m == nil {
		return nil, false
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	entry, ok := m.jobs[id]
	if !ok {
		return nil, false
	}
	return entry.snapshot(), true
}

// RunningCount returns the number of currently running jobs.
func (m *Manager) RunningCount() int {
	if m == nil {
		return 0
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	n := 0
	for _, entry := range m.jobs {
		if entry.job.Status == StatusRunning {
			n++
		}
	}
	return n
}

// Kill terminates the process group for the given job ID.
// If the job has already finished it returns nil without error.
func (m *Manager) Kill(id string) error {
	if m == nil {
		return ErrNotFound
	}
	m.mu.Lock()
	entry, ok := m.jobs[id]
	if !ok {
		m.mu.Unlock()
		return ErrNotFound
	}
	if entry.job.Status != StatusRunning {
		m.mu.Unlock()
		return nil
	}
	entry.killed = true
	cmd := entry.cmd
	m.mu.Unlock()

	killProcessGroup(cmd)
	return nil
}

// Close marks the manager closed, kills all running jobs, and waits for their
// watcher goroutines to exit.
func (m *Manager) Close() {
	if m == nil {
		return
	}
	m.mu.Lock()
	m.closed = true
	var toKill []*exec.Cmd
	for _, entry := range m.jobs {
		if entry.job.Status == StatusRunning {
			entry.killed = true
			toKill = append(toKill, entry.cmd)
		}
	}
	m.mu.Unlock()

	for _, cmd := range toKill {
		killProcessGroup(cmd)
	}
	m.wg.Wait()
}

func killProcessGroup(cmd *exec.Cmd) {
	if cmd == nil || cmd.Process == nil {
		return
	}
	pgid := cmd.Process.Pid
	if pgid > 0 {
		_ = syscall.Kill(-pgid, syscall.SIGKILL)
	}
	_ = cmd.Process.Kill()
}
