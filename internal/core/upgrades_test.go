package core

import (
	"context"
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
	"unicode/utf8"
)

type fakeToolRegistry struct {
	defs     []ToolDef
	readOnly map[string]bool
	execFn   func(ctx context.Context, name, rawArgs string) (CellResult, error)
}

func (f *fakeToolRegistry) Defs() []ToolDef               { return f.defs }
func (f *fakeToolRegistry) IsReadOnly(name string) bool   { return f.readOnly[name] }
func (f *fakeToolRegistry) Execute(ctx context.Context, name, rawArgs string) (CellResult, error) {
	return f.execFn(ctx, name, rawArgs)
}

func TestAgentLoopParallelReadOnlyAndPreExecObserverAndImages(t *testing.T) {
	var inFlight int32
	var maxInFlight int32
	var mu sync.Mutex
	var events []string

	reg := &fakeToolRegistry{
		defs: []ToolDef{
			{Type: "function", Function: ToolFunctionDef{Name: "read"}},
			{Type: "function", Function: ToolFunctionDef{Name: "view_image"}},
		},
		readOnly: map[string]bool{"read": true, "view_image": true},
		execFn: func(_ context.Context, name, _ string) (CellResult, error) {
			cur := atomic.AddInt32(&inFlight, 1)
			for {
				prev := atomic.LoadInt32(&maxInFlight)
				if cur <= prev || atomic.CompareAndSwapInt32(&maxInFlight, prev, cur) {
					break
				}
			}
			mu.Lock()
			events = append(events, "exec:"+name)
			mu.Unlock()
			time.Sleep(40 * time.Millisecond)
			atomic.AddInt32(&inFlight, -1)
			if name == "view_image" {
				return CellResult{
					OK:     true,
					Stdout: "attached dot.png",
					Images: []ImageAttachment{{MimeType: "image/png", Data: "AAAA", Label: "dot.png"}},
				}, nil
			}
			return CellResult{OK: true, Stdout: "contents"}, nil
		},
	}

	step := 0
	var sawMultimodal bool
	provider := &mockProvider{
		fn: func(_ context.Context, req CompletionRequest, _ func(string)) (CompletionResponse, error) {
			step++
			if step == 1 {
				return CompletionResponse{
					ToolCalls: []ToolCall{
						{ID: "c1", Type: "function", Function: ToolFunction{Name: "read", Arguments: `{"path":"a.go"}`}},
						{ID: "c2", Type: "function", Function: ToolFunction{Name: "read", Arguments: `{"path":"b.go"}`}},
						{ID: "c3", Type: "function", Function: ToolFunction{Name: "view_image", Arguments: `{"path":"dot.png"}`}},
					},
				}, nil
			}
			for _, m := range req.Messages {
				if m.Role == RoleUser && len(m.Parts) > 0 {
					for _, p := range m.Parts {
						if p.Type == "image_url" && p.ImageURL != nil && p.ImageURL.URL == "data:image/png;base64,AAAA" {
							sawMultimodal = true
						}
					}
				}
			}
			return CompletionResponse{Text: "done"}, nil
		},
	}

	var resultOrder []string
	obs := &TurnObserver{
		OnToolCall: func(name, _ string) {
			mu.Lock()
			events = append(events, "call:"+name)
			mu.Unlock()
		},
		OnToolResult: func(id string, _ CellResult) {
			resultOrder = append(resultOrder, id)
		},
	}

	res, err := AgentLoop(context.Background(), provider, nil, []Message{TextMessage(RoleUser, "inspect")}, LoopConfig{
		Model:        "mock",
		ToolRegistry: reg,
		Observer:     obs,
	})
	if err != nil {
		t.Fatalf("AgentLoop: %v", err)
	}
	if res.Text != "done" {
		t.Fatalf("res.Text = %q, want done", res.Text)
	}
	if atomic.LoadInt32(&maxInFlight) < 2 {
		t.Fatalf("expected consecutive read-only calls to run in parallel, maxInFlight=%d", maxInFlight)
	}
	if strings.Join(resultOrder, ",") != "c1,c2,c3" {
		t.Fatalf("expected deterministic result order c1,c2,c3, got %v", resultOrder)
	}
	if !sawMultimodal {
		t.Fatal("expected view_image output to be injected as multimodal RoleUser message")
	}
	// Verify OnToolCall fired BEFORE execution.
	if len(events) == 0 || !strings.HasPrefix(events[0], "call:") {
		t.Fatalf("expected OnToolCall before exec, events=%v", events)
	}
}

func TestAgentLoopProviderCompactionDeadlockFixAndFlag(t *testing.T) {
	turn := 0
	var sawSummary bool
	provider := &mockProvider{
		fn: func(_ context.Context, req CompletionRequest, _ func(string)) (CompletionResponse, error) {
			if len(req.Messages) > 0 && req.Messages[0].Role == RoleSystem && strings.Contains(req.Messages[0].Content, "summarization assistant") {
				return CompletionResponse{Text: "## Goal\nCompacted summary"}, nil
			}
			turn++
			if turn == 1 {
				// Report huge InputTokens even though local char/4 estimate is tiny.
				return CompletionResponse{
					ToolCalls: []ToolCall{{ID: "t1", Type: "function", Function: ToolFunction{Name: "bash", Arguments: `{"command":"echo hi"}`}}},
					Usage:     Usage{InputTokens: 9000},
				}, nil
			}
			for _, m := range req.Messages {
				if strings.Contains(m.Content, "[compaction-summary]") {
					sawSummary = true
				}
			}
			return CompletionResponse{Text: "ok"}, nil
		},
	}

	res, err := AgentLoop(context.Background(), provider, &mockExecutor{}, []Message{
		TextMessage(RoleUser, "short 1"),
		TextMessage(RoleAssistant, "short 2"),
		TextMessage(RoleUser, "short 3"),
	}, LoopConfig{
		Model:                "mock",
		MaxContextTokens:     6000,
		CompactReserveTokens: 1000,
		KeepRecentTokens:     10,
	})
	if err != nil {
		t.Fatalf("AgentLoop: %v", err)
	}
	if !res.Compacted {
		t.Fatal("expected LoopResult.Compacted == true")
	}
	if !sawSummary {
		t.Fatal("expected forced summarization when provider InputTokens > threshold")
	}
}

func TestResolveToolTimeoutEdgeCases(t *testing.T) {
	def := 120 * time.Second
	max := 600 * time.Second

	nan := math.NaN()
	pinf := math.Inf(1)
	ninf := math.Inf(-1)
	huge := 1e18
	neg := -5.0
	ok := 30.0

	if got := resolveToolTimeout(&nan, def, max); got != def {
		t.Fatalf("NaN timeout = %v, want %v", got, def)
	}
	if got := resolveToolTimeout(&pinf, def, max); got != def {
		t.Fatalf("+Inf timeout = %v, want %v", got, def)
	}
	if got := resolveToolTimeout(&ninf, def, max); got != def {
		t.Fatalf("-Inf timeout = %v, want %v", got, def)
	}
	if got := resolveToolTimeout(&neg, def, max); got != def {
		t.Fatalf("negative timeout = %v, want %v", got, def)
	}
	if got := resolveToolTimeout(&huge, def, max); got != max {
		t.Fatalf("huge timeout = %v, want %v", got, max)
	}
	if got := resolveToolTimeout(&ok, def, max); got != 30*time.Second {
		t.Fatalf("30s timeout = %v, want 30s", got)
	}
}

func TestCompactRuneSafeAndEmptySummaryGuard(t *testing.T) {
	// Multi-byte UTF-8 string must remain valid UTF-8 after serialization truncation.
	s := serializeForSummary([]Message{TextMessage(RoleUser, strings.Repeat("é", 2000))})
	if !utf8.ValidString(s) {
		t.Fatal("serializeForSummary produced invalid UTF-8")
	}

	// Empty LLM summary must NOT replace conversation history.
	emptyProv := &mockProvider{
		fn: func(_ context.Context, _ CompletionRequest, _ func(string)) (CompletionResponse, error) {
			return CompletionResponse{Text: "   \n  "}, nil
		},
	}
	msgs := []Message{
		TextMessage(RoleUser, "first"),
		TextMessage(RoleAssistant, "second"),
		TextMessage(RoleUser, "third"),
	}
	res, err := CompactMessages(context.Background(), emptyProv, "mock", msgs, 1, 1)
	if err != nil {
		t.Fatalf("CompactMessages: %v", err)
	}
	if res.Reason == CompactionSummarized {
		t.Fatal("expected empty LLM summary to be rejected")
	}
	if len(res.Messages) != len(msgs) {
		t.Fatalf("expected messages preserved, got %d want %d", len(res.Messages), len(msgs))
	}
}

func TestRepairDanglingToolCallsDropsOrphansAndUnknownIDs(t *testing.T) {
	msgs := []Message{
		{Role: RoleTool, ToolCallID: "orphan-leading", Content: "stale"},
		TextMessage(RoleUser, "hi"),
		{
			Role: RoleAssistant,
			ToolCalls: []ToolCall{
				{ID: "known-1", Type: "function", Function: ToolFunction{Name: "read"}},
			},
		},
		{Role: RoleTool, ToolCallID: "unknown-id", Content: "bogus"},
		{Role: RoleTool, ToolCallID: "known-1", Content: "real"},
		{Role: RoleTool, ToolCallID: "orphan-trailing", Content: "extra"},
	}
	repaired := RepairDanglingToolCalls(msgs)
	if len(repaired) != 3 {
		b, _ := json.Marshal(repaired)
		t.Fatalf("expected 3 messages (user + assistant + known-1 tool), got %d: %s", len(repaired), b)
	}
	if repaired[2].Role != RoleTool || repaired[2].ToolCallID != "known-1" {
		t.Fatalf("unexpected trailing tool message: %+v", repaired[2])
	}
}

func TestScanSessionMetasAppliesMetaPatchAndNullClear(t *testing.T) {
	dir := t.TempDir()
	sess, err := CreateSession(t.TempDir(), dir)
	if err != nil {
		t.Fatalf("CreateSession: %v", err)
	}
	if err := sess.SaveMessages([]Message{TextMessage(RoleUser, "hello")}, false); err != nil {
		t.Fatalf("SaveMessages: %v", err)
	}
	if err := sess.SetName("renamed-session"); err != nil {
		t.Fatalf("SetName: %v", err)
	}

	loaded, _, err := ResolveSession("renamed-session", "", dir)
	if err != nil {
		t.Fatalf("ResolveSession by patched name failed: %v", err)
	}
	if loaded.ID != sess.ID {
		t.Fatalf("loaded.ID = %q, want %q", loaded.ID, sess.ID)
	}

	// Clearing name with null should prevent matching old name.
	if err := sess.SetName(""); err != nil {
		t.Fatalf("clear name: %v", err)
	}
	if _, _, err := ResolveSession("renamed-session", "", dir); err == nil {
		t.Fatal("expected ResolveSession to fail after name cleared to null")
	}

	// Verify file exists.
	if _, err := os.Stat(filepath.Join(dir, sess.ID+".jsonl")); err != nil {
		t.Fatalf("expected session jsonl: %v", err)
	}
}
