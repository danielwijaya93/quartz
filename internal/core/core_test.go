package core

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestSessionSaveLoadRoundtrip(t *testing.T) {
	dir := t.TempDir()
	cwd := t.TempDir()

	sess, err := CreateSession(cwd, dir, WithOrigin(OriginChannel), WithModelConfig("openai", "gpt-5", "high"))
	if err != nil {
		t.Fatalf("CreateSession: %v", err)
	}
	if err := sess.SetACPBinding("acp-123", cwd, "claude-4", "medium", "auto"); err != nil {
		t.Fatalf("SetACPBinding: %v", err)
	}
	if err := sess.SetName("Email Thread 42"); err != nil {
		t.Fatalf("SetName: %v", err)
	}

	msgs := []Message{
		TextMessage(RoleUser, "hello"),
		{
			Role: RoleAssistant,
			ToolCalls: []ToolCall{
				{ID: "tc-1", Type: "function", Function: ToolFunction{Name: "python", Arguments: `{"code":"print(1)"}`}},
			},
		},
		{Role: RoleTool, ToolCallID: "tc-1", Content: "1"},
		TextMessage(RoleAssistant, "done"),
		MultimodalMessage(RoleUser, []ContentPart{
			{Type: "text", Text: "look at this"},
			{Type: "image_url", ImageURL: &ImageURL{URL: "data:image/png;base64,AAAA"}},
		}),
	}
	if err := sess.SaveMessages(msgs, false); err != nil {
		t.Fatalf("SaveMessages: %v", err)
	}
	if err := sess.SaveUsage(map[string]int{"input_tokens": 120, "output_tokens": 30}); err != nil {
		t.Fatalf("SaveUsage: %v", err)
	}

	// Inject a corrupt JSONL line to verify tolerant loading.
	f, err := os.OpenFile(sess.JSONLPath, os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		t.Fatalf("open jsonl: %v", err)
	}
	_, _ = f.WriteString("{not valid json\n")
	_ = f.Close()

	loaded, loadedMsgs, err := LoadSession(sess.ID, dir)
	if err != nil {
		t.Fatalf("LoadSession: %v", err)
	}
	if loaded.Origin != OriginChannel {
		t.Fatalf("Origin = %q, want %q", loaded.Origin, OriginChannel)
	}
	if loaded.Name != "Email Thread 42" {
		t.Fatalf("Name = %q, want Email Thread 42", loaded.Name)
	}
	if loaded.Provider != "openai" || loaded.Model != "gpt-5" || loaded.Effort != "high" {
		t.Fatalf("unexpected model config: %s/%s/%s", loaded.Provider, loaded.Model, loaded.Effort)
	}
	if loaded.ACPSessionID != "acp-123" || loaded.ACPCwd != cwd || loaded.ACPModel != "claude-4" || loaded.ACPThoughtLevel != "medium" || loaded.ACPMode != "auto" {
		t.Fatalf("unexpected ACP binding: id=%q cwd=%q model=%q thought=%q mode=%q",
			loaded.ACPSessionID, loaded.ACPCwd, loaded.ACPModel, loaded.ACPThoughtLevel, loaded.ACPMode)
	}
	if loaded.LastUsage["input_tokens"] != 120 || loaded.LastUsage["output_tokens"] != 30 {
		t.Fatalf("unexpected LastUsage: %+v", loaded.LastUsage)
	}
	if len(loadedMsgs) != len(msgs) {
		t.Fatalf("len(loadedMsgs) = %d, want %d", len(loadedMsgs), len(msgs))
	}
	if len(loadedMsgs[4].Parts) != 2 || loadedMsgs[4].Parts[1].ImageURL == nil || loadedMsgs[4].Parts[1].ImageURL.URL != "data:image/png;base64,AAAA" {
		t.Fatalf("multimodal message roundtrip mismatch: %+v", loadedMsgs[4])
	}

	// Verify session path traversal rejection.
	if _, _, err := LoadSession("../escape", dir); err == nil {
		t.Fatal("expected error for path-traversal session ID")
	}
}

func TestSessionMetaPatchAndDanglingToolRepair(t *testing.T) {
	dir := t.TempDir()
	sess, err := CreateSession(t.TempDir(), dir)
	if err != nil {
		t.Fatalf("CreateSession: %v", err)
	}
	msgs := []Message{
		TextMessage(RoleUser, "run tool"),
		{
			Role:    RoleAssistant,
			Content: "calling",
			ToolCalls: []ToolCall{
				{ID: "tc-orphan", Type: "function", Function: ToolFunction{Name: "bash", Arguments: `{"command":"ls"}`}},
			},
		},
	}
	if err := sess.SaveMessages(msgs, false); err != nil {
		t.Fatalf("SaveMessages: %v", err)
	}
	// Now patch ACP binding after file exists (appends meta_patch record).
	if err := sess.SetACPBinding("acp-after", "/work", "model-x", "high", "code"); err != nil {
		t.Fatalf("SetACPBinding: %v", err)
	}

	loaded, loadedMsgs, err := LoadSession(sess.ID, dir)
	if err != nil {
		t.Fatalf("LoadSession: %v", err)
	}
	if loaded.ACPSessionID != "acp-after" || loaded.ACPModel != "model-x" {
		t.Fatalf("meta_patch not applied: id=%q model=%q", loaded.ACPSessionID, loaded.ACPModel)
	}
	if len(loadedMsgs) != 2 || len(loadedMsgs[1].ToolCalls) != 0 || loadedMsgs[1].Content != "calling" {
		t.Fatalf("dangling tool_calls not repaired: %+v", loadedMsgs)
	}
}

type mockProvider struct {
	fn func(ctx context.Context, req CompletionRequest, onDelta func(string)) (CompletionResponse, error)
}

func (m *mockProvider) Complete(ctx context.Context, req CompletionRequest, onDelta func(string)) (CompletionResponse, error) {
	return m.fn(ctx, req, onDelta)
}

type mockExecutor struct {
	pyCalls   []string
	bashCalls []string
}

func (e *mockExecutor) ExecPython(_ context.Context, code string, _ time.Duration) (CellResult, error) {
	e.pyCalls = append(e.pyCalls, code)
	return CellResult{OK: true, Stdout: "42"}, nil
}

func (e *mockExecutor) ExecBash(_ context.Context, cmd string, _ time.Duration) (CellResult, error) {
	e.bashCalls = append(e.bashCalls, cmd)
	return CellResult{OK: true, Stdout: "ok-bash"}, nil
}

func TestAgentLoopMultiTurnToolsAndCallbacks(t *testing.T) {
	step := 0
	provider := &mockProvider{
		fn: func(_ context.Context, req CompletionRequest, onDelta func(string)) (CompletionResponse, error) {
			step++
			switch step {
			case 1:
				return CompletionResponse{
					ToolCalls: []ToolCall{
						{ID: "c1", Type: "function", Function: ToolFunction{Name: "python", Arguments: `{"code":"print(6*7)"}`}},
					},
					Usage: Usage{InputTokens: 100, OutputTokens: 20},
				}, nil
			case 2:
				if got := req.Messages[len(req.Messages)-2].Content; got != "42" {
					t.Fatalf("turn 2 expected tool result '42', got %q", got)
				}
				if got := req.Messages[len(req.Messages)-1].Content; !strings.HasPrefix(got, "[harness] step 1") {
					t.Fatalf("turn 2 expected harness meter, got %q", got)
				}
				return CompletionResponse{
					ToolCalls: []ToolCall{
						{ID: "c2", Type: "function", Function: ToolFunction{Name: "bash", Arguments: `{"command":"echo ok-bash"}`}},
					},
					Usage: Usage{InputTokens: 120, OutputTokens: 15},
				}, nil
			default:
				if onDelta != nil {
					onDelta("Answer is 42")
				}
				return CompletionResponse{
					Text:  "Answer is 42",
					Usage: Usage{InputTokens: 140, OutputTokens: 10},
				}, nil
			}
		},
	}

	exec := &mockExecutor{}
	var deltas []string
	var toolCalls []string
	var toolResults []string
	obs := &TurnObserver{
		OnTextDelta:  func(s string) { deltas = append(deltas, s) },
		OnToolCall:   func(id, _ string) { toolCalls = append(toolCalls, id) },
		OnToolResult: func(id string, res CellResult) { toolResults = append(toolResults, id+"="+res.Stdout) },
	}

	res, err := AgentLoop(context.Background(), provider, exec, []Message{TextMessage(RoleUser, "compute")}, LoopConfig{
		Model:        "mock-model",
		SystemPrompt: "Be concise.",
		MaxTurns:     5,
		Observer:     obs,
	})
	if err != nil {
		t.Fatalf("AgentLoop: %v", err)
	}
	if res.Text != "Answer is 42" || res.Turns != 3 {
		t.Fatalf("unexpected result: text=%q turns=%d", res.Text, res.Turns)
	}
	if len(exec.pyCalls) != 1 || len(exec.bashCalls) != 1 {
		t.Fatalf("expected 1 python and 1 bash call, got py=%d bash=%d", len(exec.pyCalls), len(exec.bashCalls))
	}
	if strings.Join(deltas, "") != "Answer is 42" {
		t.Fatalf("deltas = %v", deltas)
	}
	if strings.Join(toolCalls, ",") != "python,bash" {
		t.Fatalf("toolCalls = %v", toolCalls)
	}
	if strings.Join(toolResults, ",") != "c1=42,c2=ok-bash" {
		t.Fatalf("toolResults = %v", toolResults)
	}
	if res.Usage.InputTokens != 360 || res.Usage.OutputTokens != 45 {
		t.Fatalf("unexpected usage: %+v", res.Usage)
	}
}

func TestAgentLoopMaxTurnsAndCancellation(t *testing.T) {
	infiniteProvider := &mockProvider{
		fn: func(_ context.Context, _ CompletionRequest, _ func(string)) (CompletionResponse, error) {
			return CompletionResponse{
				ToolCalls: []ToolCall{
					{ID: "loop", Type: "function", Function: ToolFunction{Name: "python", Arguments: `{"code":"1"}`}},
				},
			}, nil
		},
	}
	_, err := AgentLoop(context.Background(), infiniteProvider, &mockExecutor{}, []Message{TextMessage(RoleUser, "go")}, LoopConfig{
		Model:    "mock",
		MaxTurns: 2,
	})
	if !errors.Is(err, ErrMaxTurnsExceeded) {
		t.Fatalf("err = %v, want ErrMaxTurnsExceeded", err)
	}

	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	_, err = AgentLoop(ctx, infiniteProvider, &mockExecutor{}, []Message{TextMessage(RoleUser, "go")}, LoopConfig{
		Model: "mock",
	})
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("err = %v, want context.Canceled", err)
	}
}

func TestAgentLoopCompaction(t *testing.T) {
	var compacted []CompactionResult
	var sawSummary bool
	call := 0
	provider := &mockProvider{
		fn: func(_ context.Context, req CompletionRequest, _ func(string)) (CompletionResponse, error) {
			call++
			if len(req.Messages) > 0 && req.Messages[0].Role == RoleSystem && strings.Contains(req.Messages[0].Content, "summarization assistant") {
				return CompletionResponse{Text: "## Goal\nSummarized goal"}, nil
			}
			for _, m := range req.Messages {
				if strings.Contains(m.Content, "[compaction-summary]") {
					sawSummary = true
				}
			}
			return CompletionResponse{Text: "final"}, nil
		},
	}

	longText := strings.Repeat("a", 2000)
	msgs := []Message{
		TextMessage(RoleUser, longText),
		TextMessage(RoleAssistant, longText),
		TextMessage(RoleUser, "latest question"),
	}
	res, err := AgentLoop(context.Background(), provider, &mockExecutor{}, msgs, LoopConfig{
		Model:                "mock",
		MaxContextTokens:     5000,
		CompactReserveTokens: 4500, // threshold clamped to 4096; wait: let's exceed 4096 easily
		KeepRecentTokens:     50,
		Observer: &TurnObserver{
			OnCompaction: func(r CompactionResult) { compacted = append(compacted, r) },
		},
	})
	// Threshold is clamped to 4096; make sure input exceeds 4096 if not yet compacted.
	_ = res
	_ = err
	if len(compacted) == 0 {
		msgs = []Message{
			TextMessage(RoleUser, strings.Repeat("x", 10000)),
			TextMessage(RoleAssistant, strings.Repeat("y", 10000)),
			TextMessage(RoleUser, "latest question"),
		}
		res, err = AgentLoop(context.Background(), provider, &mockExecutor{}, msgs, LoopConfig{
			Model:                "mock",
			MaxContextTokens:     5000,
			CompactReserveTokens: 500,
			KeepRecentTokens:     50,
			Observer: &TurnObserver{
				OnCompaction: func(r CompactionResult) { compacted = append(compacted, r) },
			},
		})
		if err != nil {
			t.Fatalf("AgentLoop compaction: %v", err)
		}
		if res.Text != "final" {
			t.Fatalf("res.Text = %q, want final", res.Text)
		}
	}
	if len(compacted) == 0 || !compacted[0].Changed() {
		t.Fatalf("expected compaction event, got %+v", compacted)
	}
	if !sawSummary {
		t.Fatal("expected provider to see [compaction-summary] after compaction")
	}
}

type mockACPRunner struct {
	gotSessionID string
	gotCwd       string
	gotBlocks    []ACPBlock
	gotModel     string
	gotThought   string
	gotMode      string
	result       ACPTurnResult
	err          error
}

func (r *mockACPRunner) RunPrompt(
	_ context.Context,
	acpSessionID string,
	cwd string,
	blocks []ACPBlock,
	model string,
	thoughtLevel string,
	mode string,
	onText func(string),
	onThinking func(string),
	onTool func(id, title, status string),
) (ACPTurnResult, error) {
	r.gotSessionID = acpSessionID
	r.gotCwd = cwd
	r.gotBlocks = blocks
	r.gotModel = model
	r.gotThought = thoughtLevel
	r.gotMode = mode
	if onThinking != nil {
		onThinking("hmm")
	}
	if onTool != nil {
		onTool("t1", "read file", "")
		onTool("t1", "read file", "completed")
	}
	if onText != nil {
		onText("hello ")
		onText("world")
	}
	return r.result, r.err
}

func TestACPLoopImagesAndSessionBindingPersistence(t *testing.T) {
	dir := t.TempDir()
	cwd := t.TempDir()

	sess, err := CreateSession(cwd, dir, WithOrigin(OriginChannel))
	if err != nil {
		t.Fatalf("CreateSession: %v", err)
	}
	// Pin initial binding including an old mode; live mode should override it.
	if err := sess.SetACPBinding("acp-old", cwd, "gemini-pro", "high", "old-mode"); err != nil {
		t.Fatalf("SetACPBinding: %v", err)
	}

	userMsg := MultimodalMessage(RoleUser, []ContentPart{
		{Type: "text", Text: "describe this image"},
		{Type: "image_url", ImageURL: &ImageURL{URL: "data:image/jpeg;base64,/9j/4AAQ"}},
		{Type: "image_url", ImageURL: &ImageURL{URL: "https://example.com/ignored.png"}},
	})
	msgs := []Message{userMsg}

	runner := &mockACPRunner{
		result: ACPTurnResult{
			Text:      "It is a test image.",
			SessionID: "acp-new",
			Cwd:       cwd,
			Warnings:  []string{"minor warning"},
		},
	}

	var streamed strings.Builder
	var thought strings.Builder
	var toolIDs []string
	obs := &TurnObserver{
		OnTextDelta:     func(s string) { streamed.WriteString(s) },
		OnThinkingDelta: func(s string) { thought.WriteString(s) },
		OnToolCall:      func(id, _ string) { toolIDs = append(toolIDs, id) },
	}

	reply, updated, err := ACPLoop(context.Background(), runner, sess, msgs, ACPLoopConfig{
		Cwd:      cwd,
		Mode:     "live-mode",
		Observer: obs,
	})
	if err != nil {
		t.Fatalf("ACPLoop: %v", err)
	}
	if runner.gotSessionID != "acp-old" {
		t.Fatalf("gotSessionID = %q, want acp-old", runner.gotSessionID)
	}
	if runner.gotModel != "gemini-pro" || runner.gotThought != "high" {
		t.Fatalf("unexpected model/thought: %q/%q", runner.gotModel, runner.gotThought)
	}
	if runner.gotMode != "live-mode" {
		t.Fatalf("gotMode = %q, want live-mode (must not restore old-mode from binding)", runner.gotMode)
	}
	if len(runner.gotBlocks) != 2 {
		b, _ := json.Marshal(runner.gotBlocks)
		t.Fatalf("expected 2 blocks (text + image), got %d: %s", len(runner.gotBlocks), b)
	}
	if runner.gotBlocks[0].Type != "text" || runner.gotBlocks[0].Text != "describe this image" {
		t.Fatalf("unexpected text block: %+v", runner.gotBlocks[0])
	}
	if runner.gotBlocks[1].Type != "image" || runner.gotBlocks[1].MimeType != "image/jpeg" || runner.gotBlocks[1].Data != "/9j/4AAQ" {
		t.Fatalf("unexpected image block: %+v", runner.gotBlocks[1])
	}
	if !strings.Contains(reply, "It is a test image.") || !strings.Contains(reply, "[Note: minor warning]") {
		t.Fatalf("unexpected reply: %q", reply)
	}
	if len(updated) != 2 || updated[1].Role != RoleAssistant {
		t.Fatalf("unexpected updated messages: %+v", updated)
	}
	if thought.String() != "hmm" || len(toolIDs) != 1 || toolIDs[0] != "t1" {
		t.Fatalf("observer mismatch: thought=%q toolIDs=%v", thought.String(), toolIDs)
	}

	// Reload from disk and verify updated acp_session_id and assistant reply persisted.
	reloaded, reloadedMsgs, err := LoadSession(sess.ID, dir)
	if err != nil {
		t.Fatalf("LoadSession: %v", err)
	}
	if reloaded.ACPSessionID != "acp-new" {
		t.Fatalf("persisted ACPSessionID = %q, want acp-new", reloaded.ACPSessionID)
	}
	if filepath.Clean(reloaded.ACPCwd) != filepath.Clean(cwd) {
		t.Fatalf("persisted ACPCwd = %q, want %q", reloaded.ACPCwd, cwd)
	}
	if len(reloadedMsgs) != 2 || reloadedMsgs[1].Content != reply {
		t.Fatalf("reloaded messages mismatch: %+v", reloadedMsgs)
	}
}
