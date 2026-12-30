package background

import (
	"fmt"
	"strconv"
	"strings"
	"sync"
	"time"
)

// CronJob describes an active scheduled timer or recurring cron job.
type CronJob struct {
	ID       string    `json:"id"`
	Schedule string    `json:"schedule"`
	Prompt   string    `json:"prompt"`
	Once     bool      `json:"once"`
	MaxRuns  int       `json:"max_runs"`
	Runs     int       `json:"runs"`
	NextRun  time.Time `json:"next_run"`
}

// CronEvent is delivered via OnFire whenever a CronJob triggers.
type CronEvent struct {
	ID       string
	Schedule string
	Prompt   string
	Run      int
	MaxRuns  int
}

// FormatNotice formats a cron trigger using Quartz's [cron ...] harness notice format.
func (e CronEvent) FormatNotice() string {
	runPart := fmt.Sprintf(" run:%d", e.Run)
	if e.MaxRuns > 0 {
		runPart = fmt.Sprintf(" run:%d/%d", e.Run, e.MaxRuns)
	}
	header := fmt.Sprintf(`[cron id:%s schedule:%q%s]`, e.ID, e.Schedule, runPart)
	if strings.TrimSpace(e.Prompt) != "" {
		return header + "\n" + strings.TrimSpace(e.Prompt)
	}
	return header
}

type cronEntry struct {
	job  CronJob
	stop chan struct{}
}

// CronManager manages non-blocking goroutine timers and recurring schedules.
type CronManager struct {
	// OnFire is invoked without holding internal locks whenever a schedule fires.
	OnFire func(CronEvent)

	mu     sync.Mutex
	jobs   map[string]*cronEntry
	seq    int
	closed bool
}

// NewCronManager creates a ready-to-use CronManager.
func NewCronManager(onFire func(CronEvent)) *CronManager {
	return &CronManager{
		OnFire: onFire,
		jobs:   make(map[string]*cronEntry),
	}
}

// Start registers a new timer or recurring schedule.
// Supported schedule formats:
//   - Go duration: "30s", "5m", "1h" (or "in 5m" / "every 5m")
//   - 5-field cron shorthand: "*/N * * * *" (every N minutes)
func (m *CronManager) Start(schedule, prompt string, maxRuns int, once bool) (CronJob, error) {
	interval, err := parseScheduleInterval(schedule)
	if err != nil {
		return CronJob{}, err
	}
	if once || strings.HasPrefix(strings.ToLower(strings.TrimSpace(schedule)), "in ") {
		once = true
		maxRuns = 1
	}

	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		return CronJob{}, ErrClosed
	}
	m.seq++
	id := fmt.Sprintf("cron-%d", m.seq)
	job := CronJob{
		ID:       id,
		Schedule: schedule,
		Prompt:   prompt,
		Once:     once,
		MaxRuns:  maxRuns,
		NextRun:  time.Now().Add(interval),
	}
	entry := &cronEntry{
		job:  job,
		stop: make(chan struct{}),
	}
	m.jobs[id] = entry
	m.mu.Unlock()

	go m.runLoop(entry, interval)
	return job, nil
}

func (m *CronManager) runLoop(entry *cronEntry, interval time.Duration) {
	timer := time.NewTimer(interval)
	defer timer.Stop()

	for {
		select {
		case <-entry.stop:
			return
		case <-timer.C:
			m.mu.Lock()
			if m.closed {
				m.mu.Unlock()
				return
			}
			entry.job.Runs++
			run := entry.job.Runs
			maxRuns := entry.job.MaxRuns
			done := maxRuns > 0 && run >= maxRuns
			if done {
				delete(m.jobs, entry.job.ID)
			} else {
				entry.job.NextRun = time.Now().Add(interval)
			}
			ev := CronEvent{
				ID:       entry.job.ID,
				Schedule: entry.job.Schedule,
				Prompt:   entry.job.Prompt,
				Run:      run,
				MaxRuns:  maxRuns,
			}
			cb := m.OnFire
			m.mu.Unlock()

			if cb != nil {
				cb(ev)
			}
			if done {
				return
			}
			timer.Reset(interval)
		}
	}
}

// List returns a snapshot of all currently active cron jobs.
func (m *CronManager) List() []CronJob {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make([]CronJob, 0, len(m.jobs))
	for _, e := range m.jobs {
		out = append(out, e.job)
	}
	return out
}

// Cancel stops and removes a scheduled job by ID.
func (m *CronManager) Cancel(id string) error {
	m.mu.Lock()
	entry, ok := m.jobs[id]
	if !ok {
		m.mu.Unlock()
		return ErrNotFound
	}
	delete(m.jobs, id)
	close(entry.stop)
	m.mu.Unlock()
	return nil
}

// Close cancels all active cron jobs and prevents new ones from starting.
func (m *CronManager) Close() {
	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		return
	}
	m.closed = true
	for id, e := range m.jobs {
		delete(m.jobs, id)
		close(e.stop)
	}
	m.mu.Unlock()
}

func parseScheduleInterval(raw string) (time.Duration, error) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return 0, fmt.Errorf("background: empty cron schedule")
	}
	lower := strings.ToLower(s)
	lower = strings.TrimPrefix(lower, "every ")
	lower = strings.TrimPrefix(lower, "in ")
	lower = strings.TrimSpace(lower)
	if d, err := time.ParseDuration(lower); err == nil {
		if d <= 0 {
			return 0, fmt.Errorf("background: schedule duration must be > 0")
		}
		return d, nil
	}
	// Handle common 5-field cron patterns like "*/5 * * * *" or "* * * * *".
	fields := strings.Fields(s)
	if len(fields) == 5 && fields[1] == "*" && fields[2] == "*" && fields[3] == "*" && fields[4] == "*" {
		if fields[0] == "*" {
			return time.Minute, nil
		}
		if strings.HasPrefix(fields[0], "*/") {
			if n, err := strconv.Atoi(strings.TrimPrefix(fields[0], "*/")); err == nil && n > 0 {
				return time.Duration(n) * time.Minute, nil
			}
		}
	}
	return 0, fmt.Errorf("background: unsupported schedule %q (use e.g. '30s', '5m', 'in 2m', or '*/5 * * * *')", raw)
}
