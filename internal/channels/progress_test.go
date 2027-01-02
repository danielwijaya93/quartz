package channels

import (
	"context"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type fakeProgressSink struct {
	mu       sync.Mutex
	payloads []ProgressDraftPayload
	ch       chan ProgressDraftPayload
}

func newFakeProgressSink() *fakeProgressSink {
	return &fakeProgressSink{ch: make(chan ProgressDraftPayload, 64)}
}

func (f *fakeProgressSink) UpsertProgress(_ context.Context, payload ProgressDraftPayload) error {
	f.mu.Lock()
	f.payloads = append(f.payloads, payload)
	f.mu.Unlock()
	select {
	case f.ch <- payload:
	default:
	}
	return nil
}

func (f *fakeProgressSink) last() (ProgressDraftPayload, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.payloads) == 0 {
		return ProgressDraftPayload{}, false
	}
	return f.payloads[len(f.payloads)-1], true
}

func (f *fakeProgressSink) count() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.payloads)
}

func waitForPayload(t *testing.T, sink *fakeProgressSink, timeout time.Duration, pred func(ProgressDraftPayload) bool) ProgressDraftPayload {
	t.Helper()
	deadline := time.After(timeout)
	for {
		sink.mu.Lock()
		for i := len(sink.payloads) - 1; i >= 0; i-- {
			if pred(sink.payloads[i]) {
				p := sink.payloads[i]
				sink.mu.Unlock()
				return p
			}
		}
		sink.mu.Unlock()
		select {
		case p := <-sink.ch:
			if pred(p) {
				return p
			}
		case <-deadline:
			last, _ := sink.last()
			t.Fatalf("timed out waiting for matching progress payload; last=%+v", last)
		}
	}
}

func TestDetectSudoApproval(t *testing.T) {
	tests := []struct {
		name      string
		input     string
		wantID    string
		wantURL   string
		wantMatch bool
	}{
		{
			name:      "async cli line",
			input:     "pending abc12345def6 https://sudo.example.com:9443/r/abc12345def6\n",
			wantID:    "abc12345def6",
			wantURL:   "https://sudo.example.com:9443/r/abc12345def6",
			wantMatch: true,
		},
		{
			name:      "async cli line escaped trailing separator",
			input:     "pending abc12345def6 https://sudo.example.com:9443/r/abc12345def6\\n== capture",
			wantID:    "abc12345def6",
			wantURL:   "https://sudo.example.com:9443/r/abc12345def6",
			wantMatch: true,
		},
		{
			name:      "raw approval url escaped trailing separator",
			input:     "Please approve at https://sudo.example.com:9443/r/deadbeef1234\\n== next",
			wantID:    "deadbeef1234",
			wantURL:   "https://sudo.example.com:9443/r/deadbeef1234",
			wantMatch: true,
		},
		{
			name:      "async json output",
			input:     `{"ok":true,"status":"pending","request_id":"req99887766","url":"https://sudo.example.com/r/req99887766","binary":"/usr/bin/systemctl","reason":"Restart service"}`,
			wantID:    "req99887766",
			wantURL:   "https://sudo.example.com/r/req99887766",
			wantMatch: true,
		},
		{
			name:      "raw approval url",
			input:     "Please approve at https://sudo.example.com:9443/r/deadbeef1234.",
			wantID:    "deadbeef1234",
			wantURL:   "https://sudo.example.com:9443/r/deadbeef1234",
			wantMatch: true,
		},
		{
			name:      "reject non-https non-localhost",
			input:     "pending abc12345def6 http://evil.example.com/r/abc12345def6",
			wantMatch: false,
		},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			id, app := DetectSudoApproval(tc.input)
			if tc.wantMatch {
				if id != tc.wantID || app == nil || app.URL != tc.wantURL {
					t.Fatalf("got (%q, %+v), want (%q, %q)", id, app, tc.wantID, tc.wantURL)
				}
			} else if id != "" || app != nil {
				t.Fatalf("expected no match, got (%q, %+v)", id, app)
			}
		})
	}
}

func TestEnrichApprovalFromStatusOverwritesURL(t *testing.T) {
	app := &ProgressApproval{URL: `https://sudo.example.com:9443/r/abc12345def6\n==`}
	enrichApprovalFromStatus(app, map[string]any{
		"url":        "https://sudo.example.com:9443/r/abc12345def6",
		"binary":     "/usr/bin/id",
		"reason":     "test",
		"expires_in": float64(240),
	})
	if app.URL != "https://sudo.example.com:9443/r/abc12345def6" {
		t.Fatalf("URL = %q, want clean broker URL", app.URL)
	}
	if app.Binary != "/usr/bin/id" || app.Reason != "test" || app.ExpiresAt != "240s" {
		t.Fatalf("enrichment missing: %+v", app)
	}
}

func TestProgressTrackerStreamsStepsAndCapsWindow(t *testing.T) {
	sink := newFakeProgressSink()
	tracker := NewProgressTracker(context.Background(), sink, ProgressTrackerConfig{
		RFCMessageID:  "<msg-1@example.com>",
		AgentName:     "Agy",
		AgentEmail:    "agy@example.com",
		FlushInterval: 40 * time.Millisecond,
	})
	defer tracker.Close()

	tracker.Start()
	p0 := waitForPayload(t, sink, time.Second, func(p ProgressDraftPayload) bool {
		return p.Status == "qz-running" && len(p.Steps) == 1 && p.Steps[0].Text == "Processing your request…"
	})
	if p0.AgentName != "Agy" {
		t.Fatalf("unexpected agent name: %q", p0.AgentName)
	}

	// Emit 15 tool calls; verify in-place updates and window cap to maxVisibleProgressSteps.
	for i := 1; i <= 15; i++ {
		id := fmt.Sprintf("tc-%d", i)
		tracker.HandleACPUpdate(map[string]any{
			"sessionUpdate": "tool_call",
			"toolCallId":    id,
			"title":         fmt.Sprintf("Step %d", i),
			"kind":          "execute",
			"status":        "in_progress",
		})
		if i < 15 {
			tracker.HandleACPUpdate(map[string]any{
				"sessionUpdate": "tool_call_update",
				"toolCallId":    id,
				"status":        "completed",
			})
		}
	}

	final := waitForPayload(t, sink, time.Second, func(p ProgressDraftPayload) bool {
		return len(p.Steps) == maxVisibleProgressSteps && p.Steps[len(p.Steps)-1].Text == "Step 15"
	})
	if final.Steps[0].Text != "Completed 4 earlier step(s)" || final.Steps[0].State != "done" {
		t.Fatalf("unexpected summary step: %+v", final.Steps[0])
	}
	if final.Steps[len(final.Steps)-1].State != "active" {
		t.Fatalf("expected last step active, got %+v", final.Steps[len(final.Steps)-1])
	}
}

func TestProgressTrackerPlanUpdateAddedToPayload(t *testing.T) {
	sink := newFakeProgressSink()
	tracker := NewProgressTracker(context.Background(), sink, ProgressTrackerConfig{
		RFCMessageID:  "<msg-plan@example.com>",
		AgentName:     "Agy",
		AgentEmail:    "agy@example.com",
		FlushInterval: 40 * time.Millisecond,
	})
	defer tracker.Close()

	tracker.Start()
	tracker.HandleACPUpdate(map[string]any{
		"sessionUpdate": "plan",
		"entries": []any{
			map[string]any{"content": "Step one", "status": "completed"},
			map[string]any{"content": "Step two", "status": "in_progress"},
			map[string]any{"content": "Step three", "status": "pending"},
			map[string]any{"content": "", "status": "pending"},
		},
	})

	final := waitForPayload(t, sink, time.Second, func(p ProgressDraftPayload) bool {
		return len(p.Todos) == 3
	})
	wantStates := []string{"done", "active", "pending"}
	for i, want := range wantStates {
		if final.Todos[i].State != want {
			t.Fatalf("Todos[%d].State = %q, want %q (todo: %+v)", i, final.Todos[i].State, want, final.Todos[i])
		}
	}
	if final.Todos[1].Text != "Step two" {
		t.Fatalf("unexpected active todo text: %+v", final.Todos[1])
	}
	if _, err := time.Parse(time.RFC3339, final.StartedAt); err != nil {
		t.Fatalf("StartedAt %q is not RFC3339: %v", final.StartedAt, err)
	}

	// An empty plan snapshot clears the todos.
	tracker.HandleACPUpdate(map[string]any{
		"sessionUpdate": "plan",
		"entries":       []any{},
	})
	waitForPayload(t, sink, time.Second, func(p ProgressDraftPayload) bool {
		return len(p.Todos) == 0 && p.StartedAt != ""
	})
}

func TestProgressTrackerRoutesAsyncSudoApprovalAndClearsOnCompletion(t *testing.T) {
	sink := newFakeProgressSink()
	var approved atomic.Bool

	tracker := NewProgressTracker(context.Background(), sink, ProgressTrackerConfig{
		RFCMessageID:  "<msg-sudo@example.com>",
		AgentName:     "Agy",
		FlushInterval: 30 * time.Millisecond,
		SudoPollEvery: 30 * time.Millisecond,
		SudoStatusFn: func(reqID string) (map[string]any, error) {
			if approved.Load() {
				return map[string]any{
					"ok":     true,
					"status": "completed",
				}, nil
			}
			return map[string]any{
				"ok":              true,
				"status":          "pending",
				"resolved_binary": "/usr/bin/systemctl",
				"reason":          "Restart quartz-mail.service",
				"expires_in":      240,
			}, nil
		},
	})
	defer tracker.Close()

	tracker.Start()
	tracker.HandleACPUpdate(map[string]any{
		"sessionUpdate": "tool_call_update",
		"toolCallId":    "tc-sudo",
		"title":         "Run quartz sudo req --async",
		"status":        "completed",
		"rawOutput":     "pending req12345678 https://sudo.example.com:9443/r/req12345678\n",
	})

	needs := waitForPayload(t, sink, time.Second, func(p ProgressDraftPayload) bool {
		return p.Status == "qz-needs-approval" && p.Approval != nil
	})
	if needs.Approval.URL != "https://sudo.example.com:9443/r/req12345678" {
		t.Fatalf("unexpected approval URL: %+v", needs.Approval)
	}
	if needs.Approval.Binary != "/usr/bin/systemctl" || needs.Approval.Reason != "Restart quartz-mail.service" {
		t.Fatalf("expected enriched binary/reason, got %+v", needs.Approval)
	}

	// Simulate user approving on their phone.
	approved.Store(true)
	resumed := waitForPayload(t, sink, time.Second, func(p ProgressDraftPayload) bool {
		return p.Status == "qz-running" && p.Approval == nil && p.StatusLine == "Working…"
	})
	if resumed.Approval != nil {
		t.Fatalf("expected approval cleared, got %+v", resumed.Approval)
	}
}

func TestProgressTrackerRoutesSyncSudoViaListPending(t *testing.T) {
	sink := newFakeProgressSink()
	var done atomic.Bool

	tracker := NewProgressTracker(context.Background(), sink, ProgressTrackerConfig{
		RFCMessageID:  "<msg-sync-sudo@example.com>",
		AgentName:     "Agy",
		FlushInterval: 30 * time.Millisecond,
		SudoPollEvery: 30 * time.Millisecond,
		SudoListPending: func() (map[string]any, error) {
			return map[string]any{
				"ok": true,
				"requests": []any{
					map[string]any{
						"request_id":      "syncreq998877",
						"url":             "https://sudo.example.com:9443/r/syncreq998877",
						"resolved_binary": "/usr/bin/install",
						"reason":          "Install quartz-go binary",
						"expires_in":      200,
					},
				},
			}, nil
		},
		SudoStatusFn: func(reqID string) (map[string]any, error) {
			if done.Load() {
				return map[string]any{"ok": true, "status": "completed"}, nil
			}
			return map[string]any{
				"ok":              true,
				"status":          "pending",
				"resolved_binary": "/usr/bin/install",
				"reason":          "Install quartz-go binary",
				"expires_in":      200,
			}, nil
		},
	})
	defer tracker.Close()

	tracker.Start()
	tracker.HandleACPUpdate(map[string]any{
		"sessionUpdate": "tool_call",
		"toolCallId":    "tc-sync",
		"title":         "Run command: quartz sudo req --reason 'Install' -- /usr/bin/install",
		"kind":          "execute",
		"status":        "in_progress",
	})

	needs := waitForPayload(t, sink, 2*time.Second, func(p ProgressDraftPayload) bool {
		return p.Status == "qz-needs-approval" && p.Approval != nil && p.Approval.Binary == "/usr/bin/install"
	})
	if needs.Approval.URL != "https://sudo.example.com:9443/r/syncreq998877" {
		t.Fatalf("unexpected sync approval url: %+v", needs.Approval)
	}

	done.Store(true)
	waitForPayload(t, sink, time.Second, func(p ProgressDraftPayload) bool {
		return p.Status == "qz-running" && p.Approval == nil
	})
}

func TestProgressTrackerCloseStopsLateFlushes(t *testing.T) {
	sink := newFakeProgressSink()
	tracker := NewProgressTracker(context.Background(), sink, ProgressTrackerConfig{
		RFCMessageID:  "<msg-close@example.com>",
		FlushInterval: 200 * time.Millisecond,
	})
	tracker.Start()
	tracker.RecordToolCall("tc-1", "Read file", "read", "in_progress", "", "")
	tracker.Close()
	afterClose := sink.count()
	time.Sleep(250 * time.Millisecond)
	if sink.count() != afterClose {
		t.Fatalf("expected no flushes after Close(), got %d -> %d", afterClose, sink.count())
	}
}

func TestDetectSudoApprovalValueTypedAndNested(t *testing.T) {
	id, app := DetectSudoApprovalValue(map[string]any{
		"request_id":      "typedreq1234",
		"url":             "https://sudo.example.com/r/typedreq1234",
		"resolved_binary": "/usr/bin/systemctl",
		"reason":          "reload",
		"expires_in":      120,
	})
	if id != "typedreq1234" || app == nil || app.Binary != "/usr/bin/systemctl" || app.ExpiresAt != "120s" {
		t.Fatalf("unexpected direct map match: id=%q app=%+v", id, app)
	}

	nestedID, nestedApp := DetectSudoApprovalValue([]any{
		map[string]any{
			"type": "content",
			"content": map[string]any{
				"type": "text",
				"text": "pending nested998877 https://sudo.example.com/r/nested998877\n",
			},
		},
	})
	if nestedID != "nested998877" || nestedApp == nil || nestedApp.URL != "https://sudo.example.com/r/nested998877" {
		t.Fatalf("unexpected nested content match: id=%q app=%+v", nestedID, nestedApp)
	}
}

type blockingProgressSink struct {
	mu       sync.Mutex
	started  chan struct{}
	release  chan struct{}
	payloads []ProgressDraftPayload
}

func (b *blockingProgressSink) UpsertProgress(_ context.Context, payload ProgressDraftPayload) error {
	b.mu.Lock()
	first := len(b.payloads) == 0
	b.payloads = append(b.payloads, payload)
	b.mu.Unlock()
	if first {
		close(b.started)
		<-b.release
	}
	return nil
}

func TestProgressTrackerCoalescesLatestSnapshot(t *testing.T) {
	sink := &blockingProgressSink{
		started: make(chan struct{}),
		release: make(chan struct{}),
	}
	tracker := NewProgressTracker(context.Background(), sink, ProgressTrackerConfig{
		RFCMessageID:  "<msg-coalesce@example.com>",
		FlushInterval: 10 * time.Millisecond,
	})
	defer tracker.Close()

	tracker.Start()
	select {
	case <-sink.started:
	case <-time.After(time.Second):
		t.Fatal("initial flush did not start")
	}

	// Emit a burst of steps while the first UpsertProgress is blocked.
	for i := 1; i <= 5; i++ {
		tracker.RecordToolCall(fmt.Sprintf("tc-%d", i), fmt.Sprintf("Step %d", i), "execute", "completed", "", "")
	}
	close(sink.release)

	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		sink.mu.Lock()
		n := len(sink.payloads)
		var last ProgressDraftPayload
		if n > 0 {
			last = sink.payloads[n-1]
		}
		sink.mu.Unlock()
		if n >= 2 && len(last.Steps) == 5 && last.Steps[4].Text == "Step 5" {
			if n != 2 {
				t.Fatalf("expected burst coalesced into 2 total flushes, got %d", n)
			}
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	sink.mu.Lock()
	defer sink.mu.Unlock()
	t.Fatalf("timed out waiting for coalesced flush; got %d payloads", len(sink.payloads))
}
