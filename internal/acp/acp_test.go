package acp

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

// TestMain intercepts GO_WANT_FAKE_ACP=1 to run the in-binary fake ACP server subprocess.
func TestMain(m *testing.M) {
	if os.Getenv("GO_WANT_FAKE_ACP") == "1" {
		behavior := os.Getenv("FAKE_ACP_BEHAVIOR")
		if behavior == "" {
			behavior = "echo"
		}
		runFakeACP(behavior)
		os.Exit(0)
	}
	os.Exit(m.Run())
}

// --- Fake ACP server (mirrors tests/acp/fake_agy.py) ---

func fakeOptionValues(opt map[string]any) []string {
	raw, ok := opt["options"].([]map[string]any)
	if !ok {
		return nil
	}
	out := make([]string, 0, len(raw))
	for _, item := range raw {
		if v, ok := item["value"].(string); ok {
			out = append(out, v)
		}
	}
	return out
}

func fakeSessionOptions() map[string]map[string]any {
	return map[string]map[string]any{
		"model": {
			"id":           "model",
			"name":         "Model",
			"category":     "model",
			"type":         "select",
			"currentValue": "fake-base",
			"options": []map[string]any{
				{"value": "fake-base", "name": "Fake Base"},
				{"value": "fake-alt", "name": "Fake Alt"},
			},
		},
		"thought_level": {
			"id":           "thought_level",
			"name":         "Thinking Level",
			"category":     "thought_level",
			"type":         "select",
			"currentValue": "high",
			"options": []map[string]any{
				{"value": "low", "name": "Low"},
				{"value": "high", "name": "High"},
			},
		},
		"mode": {
			"id":           "mode",
			"name":         "Mode",
			"category":     "mode",
			"type":         "select",
			"currentValue": "default",
			"options": []map[string]any{
				{"value": "default", "name": "Default"},
				{"value": "accept-edits", "name": "Accept edits"},
				{"value": "auto", "name": "Auto"},
				{"value": "plan", "name": "Plan"},
			},
		},
	}
}

type fakeServer struct {
	behavior string
	writeMu  sync.Mutex

	mu             sync.Mutex
	counter        int
	sessions       map[string]map[string]string
	cancelChs      map[string]chan struct{}
	reversePending map[string]chan map[string]any
}

func runFakeACP(behavior string) {
	srv := &fakeServer{
		behavior:       behavior,
		sessions:       make(map[string]map[string]string),
		cancelChs:      make(map[string]chan struct{}),
		reversePending: make(map[string]chan map[string]any),
	}
	sc := bufio.NewScanner(os.Stdin)
	sc.Buffer(make([]byte, 64*1024), 16*1024*1024)
	var wg sync.WaitGroup
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" {
			continue
		}
		var msg map[string]any
		if err := json.Unmarshal([]byte(line), &msg); err != nil {
			continue
		}
		wg.Add(1)
		go func(m map[string]any) {
			defer wg.Done()
			srv.handle(m)
		}(msg)
	}
	wg.Wait()
}

func (s *fakeServer) send(obj map[string]any) {
	data, err := json.Marshal(obj)
	if err != nil {
		return
	}
	data = append(data, '\n')
	s.writeMu.Lock()
	_, _ = os.Stdout.Write(data)
	s.writeMu.Unlock()
}

func (s *fakeServer) notifyUpdate(sessionID string, update map[string]any) {
	s.send(map[string]any{
		"jsonrpc": "2.0",
		"method":  "session/update",
		"params": map[string]any{
			"sessionId": sessionID,
			"update":    update,
		},
	})
}

func (s *fakeServer) buildOptions(sessionID string) []map[string]any {
	s.mu.Lock()
	state := s.sessions[sessionID]
	s.mu.Unlock()
	tmpl := fakeSessionOptions()
	order := []string{"model", "thought_level", "mode"}
	out := make([]map[string]any, 0, len(order))
	for _, k := range order {
		item := tmpl[k]
		if v, ok := state[k]; ok {
			item["currentValue"] = v
		}
		out = append(out, item)
	}
	return out
}

func (s *fakeServer) sessionResult(sessionID string) map[string]any {
	s.mu.Lock()
	mode := s.sessions[sessionID]["mode"]
	if mode == "" {
		mode = "default"
	}
	s.mu.Unlock()
	return map[string]any{
		"sessionId": sessionID,
		"models": map[string]any{
			"availableModels": []map[string]any{
				{"modelId": "fake-base-high", "name": "Fake Base (High)"},
				{"modelId": "fake-alt-low", "name": "Fake Alt (Low)"},
			},
			"currentModelId": "fake-base-high",
		},
		"modes": map[string]any{
			"currentModeId": mode,
			"availableModes": []map[string]any{
				{"id": "default", "name": "Default"},
				{"id": "accept-edits", "name": "Accept edits"},
				{"id": "auto", "name": "Auto"},
				{"id": "plan", "name": "Plan"},
			},
		},
		"configOptions": s.buildOptions(sessionID),
	}
}

func (s *fakeServer) handle(msg map[string]any) {
	method, _ := msg["method"].(string)
	reqID := msg["id"]
	params := asMap(msg["params"])

	if method == "" {
		// Response to a reverse request.
		idKey := idString(reqID)
		s.mu.Lock()
		ch := s.reversePending[idKey]
		delete(s.reversePending, idKey)
		s.mu.Unlock()
		if ch != nil {
			if res, ok := msg["result"].(map[string]any); ok {
				ch <- res
			} else {
				ch <- map[string]any{"error": msg["error"]}
			}
		}
		return
	}

	switch method {
	case "initialize":
		s.send(map[string]any{
			"jsonrpc": "2.0",
			"id":      reqID,
			"result": map[string]any{
				"protocolVersion": 1,
				"agentInfo":       map[string]any{"name": "Fake ACP Server", "version": "0-go-test"},
				"authMethods":     []map[string]any{{"id": "oauth-personal", "name": "Continue with Google"}},
				"agentCapabilities": map[string]any{
					"loadSession": true,
				},
			},
		})
	case "session/new":
		s.mu.Lock()
		s.counter++
		sid := fmt.Sprintf("fake-session-%d", s.counter)
		s.sessions[sid] = make(map[string]string)
		s.cancelChs[sid] = make(chan struct{})
		s.mu.Unlock()
		s.send(map[string]any{
			"jsonrpc": "2.0",
			"id":      reqID,
			"result":  s.sessionResult(sid),
		})
	case "session/load", "session/resume":
		sid := asString(params["sessionId"])
		if sid == "missing-session" {
			s.send(map[string]any{
				"jsonrpc": "2.0",
				"id":      reqID,
				"error":   map[string]any{"code": -32002, "message": "Session not found: " + sid},
			})
			return
		}
		s.mu.Lock()
		if _, ok := s.sessions[sid]; !ok {
			s.sessions[sid] = make(map[string]string)
			s.cancelChs[sid] = make(chan struct{})
		}
		s.mu.Unlock()
		s.send(map[string]any{
			"jsonrpc": "2.0",
			"id":      reqID,
			"result":  s.sessionResult(sid),
		})
	case "session/set_config_option":
		sid := asString(params["sessionId"])
		configID := asString(params["configId"])
		value := asString(params["value"])
		tmpl := fakeSessionOptions()
		opt, ok := tmpl[configID]
		if !ok {
			s.send(map[string]any{
				"jsonrpc": "2.0",
				"id":      reqID,
				"error":   map[string]any{"code": -32602, "message": "invalid config id"},
			})
			return
		}
		valid := fakeOptionValues(opt)
		found := false
		for _, v := range valid {
			if v == value {
				found = true
				break
			}
		}
		s.mu.Lock()
		state, exists := s.sessions[sid]
		if !exists || !found {
			s.mu.Unlock()
			s.send(map[string]any{
				"jsonrpc": "2.0",
				"id":      reqID,
				"error":   map[string]any{"code": -32602, "message": "invalid config value"},
			})
			return
		}
		state[configID] = value
		s.mu.Unlock()
		s.send(map[string]any{
			"jsonrpc": "2.0",
			"id":      reqID,
			"result":  map[string]any{"configOptions": s.buildOptions(sid)},
		})
	case "session/set_mode":
		sid := asString(params["sessionId"])
		modeID := asString(params["modeId"])
		s.mu.Lock()
		if _, ok := s.sessions[sid]; !ok {
			s.sessions[sid] = make(map[string]string)
		}
		s.sessions[sid]["mode"] = modeID
		s.mu.Unlock()
		s.send(map[string]any{
			"jsonrpc": "2.0",
			"id":      reqID,
			"result":  map[string]any{},
		})
	case "session/prompt":
		s.handlePrompt(reqID, params)
	case "session/close":
		s.send(map[string]any{
			"jsonrpc": "2.0",
			"id":      reqID,
			"result":  map[string]any{},
		})
	case "session/cancel":
		sid := asString(params["sessionId"])
		s.mu.Lock()
		ch := s.cancelChs[sid]
		if ch != nil {
			select {
			case <-ch:
			default:
				close(ch)
			}
		}
		pending := s.reversePending
		s.reversePending = make(map[string]chan map[string]any)
		s.mu.Unlock()
		for _, pch := range pending {
			select {
			case pch <- map[string]any{"outcome": map[string]any{"outcome": "cancelled"}}:
			default:
			}
		}
	default:
		if reqID != nil {
			s.send(map[string]any{
				"jsonrpc": "2.0",
				"id":      reqID,
				"error":   map[string]any{"code": -32601, "message": "unknown method " + method},
			})
		}
	}
}

func (s *fakeServer) handlePrompt(reqID any, params map[string]any) {
	sid := asString(params["sessionId"])
	var textParts []string
	if rawBlocks, ok := params["prompt"].([]any); ok {
		for _, item := range rawBlocks {
			b := asMap(item)
			if asString(b["type"]) == "text" {
				textParts = append(textParts, asString(b["text"]))
			}
		}
	}
	promptText := strings.Join(textParts, " ")

	s.mu.Lock()
	cancelCh := make(chan struct{})
	s.cancelChs[sid] = cancelCh
	s.mu.Unlock()

	s.notifyUpdate(sid, map[string]any{"sessionUpdate": "usage_update", "used": 10, "size": 1000})

	if s.behavior == "big" {
		s.notifyUpdate(sid, map[string]any{
			"sessionUpdate": "available_commands_update",
			"availableCommands": []map[string]any{
				{"name": "big", "description": strings.Repeat("x", 200*1024)},
			},
		})
	}

	if s.behavior == "permission" || s.behavior == "permission-opaque" {
		s.notifyUpdate(sid, map[string]any{
			"sessionUpdate": "tool_call",
			"toolCallId":    "call-1",
			"name":          "run_command",
			"args":          map[string]any{"CommandLine": "run fake tests"},
			"status":        "in_progress",
			"kind":          "execute",
			"title":         "run fake tests",
		})
		ch := make(chan map[string]any, 1)
		s.mu.Lock()
		s.reversePending["perm-1"] = ch
		s.mu.Unlock()

		options := []map[string]any{
			{"optionId": "allow", "name": "Allow"},
			{"optionId": "deny", "name": "Deny"},
		}
		if s.behavior == "permission-opaque" {
			options = []map[string]any{
				{"optionId": "opt-42", "kind": "allow_once", "name": "Approve once"},
				{"optionId": "opt-99", "kind": "reject_once", "name": "Reject"},
			}
		}
		s.send(map[string]any{
			"jsonrpc": "2.0",
			"id":      "perm-1",
			"method":  "session/request_permission",
			"params": map[string]any{
				"sessionId": sid,
				"toolCall":  map[string]any{"toolCallId": "call-1", "title": "run fake tests", "kind": "execute"},
				"options":   options,
			},
		})
		allowed := false
		select {
		case decision := <-ch:
			outcome := asMap(decision["outcome"])
			allowed = asString(outcome["outcome"]) == "selected"
		case <-time.After(10 * time.Second):
		}
		status := "failed"
		if allowed {
			status = "completed"
		}
		s.notifyUpdate(sid, map[string]any{
			"sessionUpdate": "tool_call_update",
			"toolCallId":    "call-1",
			"name":          "run_command",
			"status":        status,
			"kind":          "execute",
			"title":         "run fake tests",
		})
	}

	if s.behavior == "reverse-unknown" {
		ch := make(chan map[string]any, 1)
		s.mu.Lock()
		s.reversePending["rev-1"] = ch
		s.mu.Unlock()
		s.send(map[string]any{
			"jsonrpc": "2.0",
			"id":      "rev-1",
			"method":  "fs/read_text_file",
			"params":  map[string]any{"sessionId": sid, "path": "/nonexistent"},
		})
		code := ""
		select {
		case reply := <-ch:
			errObj := asMap(reply["error"])
			if errObj["code"] != nil {
				code = idString(errObj["code"])
			}
		case <-time.After(5 * time.Second):
		}
		s.notifyUpdate(sid, map[string]any{
			"sessionUpdate": "agent_message_chunk",
			"content":       map[string]any{"type": "text", "text": fmt.Sprintf("echo: %s reverse-code:%s", promptText, code)},
		})
		s.send(map[string]any{"jsonrpc": "2.0", "id": reqID, "result": map[string]any{"stopReason": "end_turn"}})
		return
	}

	if s.behavior == "long" {
		for i := 0; i < 150; i++ {
			select {
			case <-cancelCh:
				s.send(map[string]any{"jsonrpc": "2.0", "id": reqID, "result": map[string]any{"stopReason": "cancelled"}})
				return
			default:
			}
			s.notifyUpdate(sid, map[string]any{
				"sessionUpdate": "agent_thought_chunk",
				"content":       map[string]any{"type": "text", "text": "working... "},
			})
			select {
			case <-cancelCh:
				s.send(map[string]any{"jsonrpc": "2.0", "id": reqID, "result": map[string]any{"stopReason": "cancelled"}})
				return
			case <-time.After(100 * time.Millisecond):
			}
		}
	}

	if s.behavior == "slow" {
		time.Sleep(150 * time.Millisecond)
	}

	s.notifyUpdate(sid, map[string]any{
		"sessionUpdate": "agent_message_chunk",
		"content":       map[string]any{"type": "text", "text": "echo: " + promptText},
	})
	s.send(map[string]any{"jsonrpc": "2.0", "id": reqID, "result": map[string]any{"stopReason": "end_turn"}})
}

// --- Test helpers ---

func fakeArgv(t *testing.T, behavior string) []string {
	t.Helper()
	t.Setenv("GO_WANT_FAKE_ACP", "1")
	t.Setenv("FAKE_ACP_BEHAVIOR", behavior)
	return []string{os.Args[0], "-test.run=^TestFakeACPNop$"}
}

// TestFakeACPNop is a no-op test entry point used as the argv target for the helper subprocess.
func TestFakeACPNop(t *testing.T) {}

func textBlocks(text string) []map[string]any {
	return []map[string]any{{"type": "text", "text": text}}
}

func newTestManager(t *testing.T, behavior string, cfg *AcpConfig) *Manager {
	t.Helper()
	if cfg == nil {
		d := DefaultConfig()
		cfg = &d
	}
	argv := fakeArgv(t, behavior)
	m := NewManager(t.TempDir(), cfg, WithCommandArgv(argv))
	t.Cleanup(func() { _ = m.Close() })
	return m
}

// --- Tests ---

func TestClientInitializeNewLoadPrompt(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	var mu sync.Mutex
	var chunks []string
	client := NewClient(
		fakeArgv(t, "echo"),
		WithOnUpdate(func(sessionID string, update map[string]any) {
			if asString(update["sessionUpdate"]) == "agent_message_chunk" {
				mu.Lock()
				chunks = append(chunks, asString(asMap(update["content"])["text"]))
				mu.Unlock()
			}
		}),
	)
	defer func() { _ = client.Close() }()

	if err := client.Start(ctx); err != nil {
		t.Fatalf("Start: %v", err)
	}
	initRes, err := client.Initialize(ctx)
	if err != nil {
		t.Fatalf("Initialize: %v", err)
	}
	if initRes.AgentName != "Fake ACP Server" {
		t.Fatalf("unexpected agent name: %q", initRes.AgentName)
	}
	if initRes.ProtocolVersion == nil || *initRes.ProtocolVersion != 1 {
		t.Fatalf("unexpected protocol version: %v", initRes.ProtocolVersion)
	}

	sess, err := client.NewSession(ctx, t.TempDir(), nil)
	if err != nil {
		t.Fatalf("NewSession: %v", err)
	}
	if !strings.HasPrefix(sess.SessionID, "fake-session-") {
		t.Fatalf("unexpected session id: %q", sess.SessionID)
	}

	if err := client.SetModel(ctx, sess.SessionID, "fake-alt"); err != nil {
		t.Fatalf("SetModel: %v", err)
	}
	if err := client.SetMode(ctx, sess.SessionID, "plan"); err != nil {
		t.Fatalf("SetMode: %v", err)
	}

	stop, err := client.Prompt(ctx, sess.SessionID, textBlocks("hello client"))
	if err != nil {
		t.Fatalf("Prompt: %v", err)
	}
	if stop != "end_turn" {
		t.Fatalf("unexpected stopReason: %q", stop)
	}

	mu.Lock()
	got := strings.Join(chunks, "")
	mu.Unlock()
	if !strings.Contains(got, "echo: hello client") {
		t.Fatalf("unexpected streamed text: %q", got)
	}

	loaded, err := client.LoadSession(ctx, "persisted-session-99", t.TempDir(), nil)
	if err != nil {
		t.Fatalf("LoadSession: %v", err)
	}
	if loaded.SessionID != "persisted-session-99" {
		t.Fatalf("unexpected loaded session id: %q", loaded.SessionID)
	}
}

func TestManagerRunPromptAndSubscribe(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	m := newTestManager(t, "echo", nil)
	var mu sync.Mutex
	var subTexts []string
	var inlineTexts []string

	// First create session so we can subscribe by sessionID.
	h, err := m.EnsureSession(ctx, "thread-1", "", &SessionSettings{Mode: "plan", ThoughtLevel: "low"}, "")
	if err != nil {
		t.Fatalf("EnsureSession: %v", err)
	}
	if h.ThoughtLevel != "low" || h.Mode != "plan" {
		t.Fatalf("unexpected settings: %+v", h.Settings())
	}

	unsub := m.Subscribe(h.SessionID, func(update map[string]any) {
		if asString(update["sessionUpdate"]) == "agent_message_chunk" {
			mu.Lock()
			subTexts = append(subTexts, asString(asMap(update["content"])["text"]))
			mu.Unlock()
		}
	})
	defer unsub()

	res, err := m.RunPrompt(ctx, h.SessionID, "", textBlocks("hello world"), &SessionSettings{Mode: "plan", ThoughtLevel: "low"}, func(update map[string]any) {
		if asString(update["sessionUpdate"]) == "agent_message_chunk" {
			mu.Lock()
			inlineTexts = append(inlineTexts, asString(asMap(update["content"])["text"]))
			mu.Unlock()
		}
	})
	if err != nil {
		t.Fatalf("RunPrompt: %v", err)
	}
	if res.StopReason != "end_turn" {
		t.Fatalf("stopReason = %q, want end_turn", res.StopReason)
	}
	if !strings.Contains(res.Text, "echo: hello world") {
		t.Fatalf("text = %q, want echo: hello world", res.Text)
	}
	if res.ContextUsed == nil || *res.ContextUsed != 10 {
		t.Fatalf("expected contextUsed=10, got %v", res.ContextUsed)
	}
	mu.Lock()
	defer mu.Unlock()
	if !strings.Contains(strings.Join(subTexts, ""), "echo: hello world") {
		t.Fatalf("subscriber did not receive streamed text: %v", subTexts)
	}
	if !strings.Contains(strings.Join(inlineTexts, ""), "echo: hello world") {
		t.Fatalf("onUpdate did not receive streamed text: %v", inlineTexts)
	}
}

func TestManagerBackgroundWakeRouting(t *testing.T) {
	d := DefaultConfig()
	m := NewManager(t.TempDir(), &d)
	defer func() { _ = m.Close() }()
	m.bySessionID["sess-wake"] = &SessionHandle{SessionID: "sess-wake"}

	var mu sync.Mutex
	var wokeSession, wokeNotice string
	wakeDone := make(chan struct{}, 1)
	m.SetBackgroundWakeHandler(func(sessionID string, notice string) {
		mu.Lock()
		wokeSession = sessionID
		wokeNotice = notice
		mu.Unlock()
		select {
		case wakeDone <- struct{}{}:
		default:
		}
	})
	var subUpdates []map[string]any
	subDone := make(chan struct{}, 1)
	unsub := m.Subscribe("sess-wake", func(update map[string]any) {
		mu.Lock()
		subUpdates = append(subUpdates, update)
		mu.Unlock()
		select {
		case subDone <- struct{}{}:
		default:
		}
	})
	defer unsub()

	m.onSessionUpdate("sess-wake", map[string]any{
		"sessionUpdate": "quartz_bg_wake",
		"notice":        "[cron id:cron-1]\nCheck progress",
	})

	select {
	case <-wakeDone:
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for async wake handler")
	}

	mu.Lock()
	if wokeSession != "sess-wake" || wokeNotice != "[cron id:cron-1]\nCheck progress" {
		t.Fatalf("wake handler got session=%q notice=%q", wokeSession, wokeNotice)
	}
	if len(subUpdates) != 0 {
		t.Fatalf("wake update leaked to turn subscribers: %v", subUpdates)
	}
	mu.Unlock()

	// Ordinary updates still reach subscribers.
	m.onSessionUpdate("sess-wake", map[string]any{"sessionUpdate": "agent_message_chunk", "content": map[string]any{"type": "text", "text": "hi"}})
	select {
	case <-subDone:
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for async subscriber update")
	}
	mu.Lock()
	defer mu.Unlock()
	if len(subUpdates) != 1 {
		t.Fatalf("expected ordinary update to reach subscriber, got %v", subUpdates)
	}
}

func TestOversizedNotificationSurvives(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	m := newTestManager(t, "big", nil)
	res, err := m.RunPrompt(ctx, "", "", textBlocks("big incoming"), nil, nil)
	if err != nil {
		t.Fatalf("RunPrompt: %v", err)
	}
	if !strings.Contains(res.Text, "echo: big incoming") {
		t.Fatalf("unexpected text: %q", res.Text)
	}
}

func TestPermissionAutoAllowAndDeny(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	// Denied in accept-edits mode for kind=execute.
	mDeny := newTestManager(t, "permission", nil)
	resDeny, err := mDeny.RunPrompt(ctx, "", "", textBlocks("run tests"), &SessionSettings{Mode: "accept-edits"}, nil)
	if err != nil {
		t.Fatalf("RunPrompt deny: %v", err)
	}
	if len(resDeny.ToolCalls) != 1 || resDeny.ToolCalls[0].Status != "failed" {
		t.Fatalf("expected denied tool call status=failed, got %+v", resDeny.ToolCalls)
	}

	// Allowed in auto mode with opaque optionId & kind=allow_once.
	mAllow := newTestManager(t, "permission-opaque", nil)
	resAllow, err := mAllow.RunPrompt(ctx, "", "", textBlocks("run tests"), &SessionSettings{Mode: "auto"}, nil)
	if err != nil {
		t.Fatalf("RunPrompt allow: %v", err)
	}
	if len(resAllow.ToolCalls) != 1 || resAllow.ToolCalls[0].Status != "completed" {
		t.Fatalf("expected allowed tool call status=completed, got %+v", resAllow.ToolCalls)
	}
}

func TestReverseUnknownMethodReturnsMethodNotFound(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	m := newTestManager(t, "reverse-unknown", nil)
	res, err := m.RunPrompt(ctx, "", "", textBlocks("hi"), nil, nil)
	if err != nil {
		t.Fatalf("RunPrompt: %v", err)
	}
	if !strings.Contains(res.Text, "reverse-code:-32601") {
		t.Fatalf("expected -32601 in reply, got %q", res.Text)
	}
}

func TestCancelPromptReleasesLock(t *testing.T) {
	m := newTestManager(t, "long", nil)
	ctx, cancel := context.WithTimeout(context.Background(), 350*time.Millisecond)
	defer cancel()

	started := time.Now()
	res, err := m.RunPrompt(ctx, "cancel-sess", "", textBlocks("count slowly"), nil, nil)
	elapsed := time.Since(started)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("expected context.DeadlineExceeded, got %v", err)
	}
	if res.StopReason != "cancelled" {
		t.Fatalf("expected stopReason=cancelled, got %q", res.StopReason)
	}
	if elapsed > 5*time.Second {
		t.Fatalf("cancel took too long: %v", elapsed)
	}
}

func TestEmptySessionIDNoDefaultContamination(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	m := newTestManager(t, "echo", nil)
	r1, err := m.RunPrompt(ctx, "", "", textBlocks("first"), nil, nil)
	if err != nil {
		t.Fatalf("first RunPrompt: %v", err)
	}
	r2, err := m.RunPrompt(ctx, "", "", textBlocks("second"), nil, nil)
	if err != nil {
		t.Fatalf("second RunPrompt: %v", err)
	}
	if r1.SessionID == "" || r2.SessionID == "" {
		t.Fatalf("expected non-empty session IDs, got %q and %q", r1.SessionID, r2.SessionID)
	}
	if r1.SessionID == r2.SessionID {
		t.Fatalf("expected distinct sessions for empty sessionID calls, both got %q", r1.SessionID)
	}
	m.stateMu.Lock()
	_, hasDefault := m.sessions["__default__"]
	m.stateMu.Unlock()
	if hasDefault {
		t.Fatalf("unexpected __default__ key in manager sessions")
	}
}

func TestTruncateRunesUTF8(t *testing.T) {
	in := "héllo🌍wörld"
	got, truncated := truncateRunes(in, 6)
	if !truncated {
		t.Fatalf("expected truncated=true")
	}
	if got != "héllo🌍" {
		t.Fatalf("unexpected rune truncation: %q", got)
	}
	same, truncated := truncateRunes(in, 50)
	if truncated || same != in {
		t.Fatalf("expected unchanged string, got %q (truncated=%v)", same, truncated)
	}
}

func TestCrashRecoveryRestart(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	m := newTestManager(t, "echo", nil)
	first, err := m.RunPrompt(ctx, "crash-sess", "", textBlocks("before crash"), &SessionSettings{ThoughtLevel: "low", Mode: "plan"}, nil)
	if err != nil {
		t.Fatalf("first RunPrompt: %v", err)
	}
	if !strings.Contains(first.Text, "echo: before crash") {
		t.Fatalf("unexpected first text: %q", first.Text)
	}

	// Simulate abrupt crash by killing the subprocess group.
	m.stateMu.Lock()
	c := m.client
	m.stateMu.Unlock()
	if c == nil {
		t.Fatal("expected live client")
	}
	c.mu.Lock()
	pid := c.cmd.Process.Pid
	c.mu.Unlock()
	_ = syscall.Kill(-pid, syscall.SIGKILL)

	// Wait for readerLoop to notice EOF.
	deadline := time.Now().Add(3 * time.Second)
	for c.IsAlive() && time.Now().Before(deadline) {
		time.Sleep(20 * time.Millisecond)
	}
	if c.IsAlive() {
		t.Fatal("client should be dead after SIGKILL")
	}

	// Next prompt must respawn and succeed transparently.
	second, err := m.RunPrompt(ctx, first.SessionID, "", textBlocks("after crash"), &SessionSettings{ThoughtLevel: "low", Mode: "plan"}, nil)
	if err != nil {
		t.Fatalf("second RunPrompt after crash: %v", err)
	}
	if !strings.Contains(second.Text, "echo: after crash") {
		t.Fatalf("unexpected second text: %q", second.Text)
	}
	if second.SessionID != first.SessionID {
		t.Fatalf("expected resumed session id %q, got %q", first.SessionID, second.SessionID)
	}
}

func TestThoughtLevelDowngradeAndSuffixedModel(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	m := newTestManager(t, "echo", nil)
	h, err := m.EnsureSession(ctx, "t-downgrade", "", &SessionSettings{Model: "fake-alt", ThoughtLevel: "xhigh", Mode: "auto"}, "")
	if err != nil {
		t.Fatalf("EnsureSession downgrade: %v", err)
	}
	if h.Model != "fake-alt" || h.ThoughtLevel != "high" {
		t.Fatalf("unexpected settings after downgrade: %+v", h.Settings())
	}
	if len(h.Warnings) == 0 || !strings.Contains(h.Warnings[0], "thought level") {
		t.Fatalf("expected thought level warning, got %v", h.Warnings)
	}

	cfg := DefaultConfig()
	cfg.Model = "fake-alt-low"
	m2 := newTestManager(t, "echo", &cfg)
	h2, err := m2.EnsureSession(ctx, "t-suffix", "", nil, "")
	if err != nil {
		t.Fatalf("EnsureSession suffix: %v", err)
	}
	if h2.Model != "fake-alt" || h2.ThoughtLevel != "low" || len(h2.Warnings) != 0 {
		t.Fatalf("unexpected suffixed resolution: model=%q thought=%q warnings=%v", h2.Model, h2.ThoughtLevel, h2.Warnings)
	}
}

func TestConcurrentPromptsOnDifferentSessions(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	m := newTestManager(t, "slow", nil)
	var done atomic.Int32
	var wg sync.WaitGroup
	errs := make(chan error, 2)

	for _, name := range []string{"a", "b"} {
		wg.Add(1)
		go func(id string) {
			defer wg.Done()
			res, err := m.RunPrompt(ctx, "sess-"+id, "", textBlocks("from "+id), nil, nil)
			if err != nil {
				errs <- err
				return
			}
			if !strings.Contains(res.Text, "echo: from "+id) {
				errs <- fmt.Errorf("unexpected text for %s: %q", id, res.Text)
				return
			}
			done.Add(1)
		}(name)
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatalf("concurrent prompt failed: %v", err)
	}
	if done.Load() != 2 {
		t.Fatalf("expected 2 completed prompts, got %d", done.Load())
	}
}

func TestDoctorReport(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	m := newTestManager(t, "echo", nil)
	report := m.Doctor(ctx)
	if !report.Found || report.Error != "" {
		t.Fatalf("unexpected doctor report: %+v", report)
	}
	if report.AgentName != "Fake ACP Server" {
		t.Fatalf("unexpected agent name: %q", report.AgentName)
	}
	if len(report.Models) == 0 || len(report.ThoughtLevels) != 2 {
		t.Fatalf("unexpected models/thoughts: %+v", report)
	}
}

func TestLoadConfigAndPolicyMatrix(t *testing.T) {
	t.Setenv("TEST_ACP_BIN", "/opt/fake/agy")
	dir := t.TempDir()
	path := filepath.Join(dir, "acp.json")
	raw := `{
		"enabled": true,
		"command": "${TEST_ACP_BIN}",
		"args": ["--flag", "${TEST_ACP_BIN}"],
		"mode": "plan",
		"model": "gemini-4-neon",
		"thought_level": "medium",
		"timeout_s": 999999,
		"cancel_grace_s": 99,
		"idle_process_timeout_s": -5,
		"permission_policy": {"execute": false}
	}`
	if err := os.WriteFile(path, []byte(raw), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg := LoadConfig(path)
	if cfg.Command != "/opt/fake/agy" {
		t.Fatalf("command = %q", cfg.Command)
	}
	if len(cfg.Args) != 2 || cfg.Args[1] != "/opt/fake/agy" {
		t.Fatalf("args = %v", cfg.Args)
	}
	if cfg.TimeoutS != 86400.0 || cfg.CancelGraceS != 3.0 || cfg.IdleProcessTimeoutS != 0.0 {
		t.Fatalf("timeout clamping wrong: timeout=%v grace=%v idle=%v", cfg.TimeoutS, cfg.CancelGraceS, cfg.IdleProcessTimeoutS)
	}
	if cfg.PermissionPolicy.AllowsKind("execute") {
		t.Fatal("execute should be disallowed")
	}
	if !cfg.PermissionPolicy.AllowsKind("read") {
		t.Fatal("read should be allowed")
	}

	m := NewManager(dir, nil)
	if m.policyDenialReason("read", "plan") != "" {
		t.Fatal("read should be allowed in plan")
	}
	if m.policyDenialReason("edit", "plan") == "" {
		t.Fatal("edit should be denied in plan")
	}
	if m.policyDenialReason("edit", "accept-edits") != "" {
		t.Fatal("edit should be allowed in accept-edits")
	}
	if m.policyDenialReason("execute", "accept-edits") == "" {
		t.Fatal("execute should be denied in accept-edits")
	}
	if m.policyDenialReason("execute", "auto") != "" {
		t.Fatal("execute should be allowed in auto")
	}
	if m.policyDenialReason("unknown-kind", "auto") == "" {
		t.Fatal("unknown kind should be denied")
	}
}

func TestTurnAccumulatorCollectsAttachmentsFromMeta(t *testing.T) {
	acc := newTurnAccumulator(nil, nil)
	acc.feed(map[string]any{
		"sessionUpdate": "tool_call_update",
		"toolCallId":    "tc-1",
		"_meta": map[string]any{
			"quartzAttachments": []any{
				map[string]any{"path": "/tmp/a.png", "name": "a.png", "mime_type": "image/png", "size": 166261},
				map[string]any{"path": "", "name": "ignored.png", "mime_type": "image/png"},
			},
		},
	})
	acc.feed(map[string]any{
		"sessionUpdate": "tool_call_update",
		"toolCallId":    "tc-2",
		"_meta": map[string]any{
			"quartzAttachments": []any{
				map[string]any{"path": "/tmp/a.png", "name": "a.png", "mime_type": "image/png"},
				map[string]any{"path": "/tmp/b.txt"},
			},
		},
	})
	_, _, _, atts, _, _ := acc.snapshot()
	if len(atts) != 2 {
		t.Fatalf("attachments = %v, want 2 deduped entries", atts)
	}
	if atts[0].Path != "/tmp/a.png" || atts[0].Filename != "a.png" || atts[0].ContentType != "image/png" {
		t.Fatalf("atts[0] = %+v, want /tmp/a.png image/png", atts[0])
	}
	if atts[1].Path != "/tmp/b.txt" || atts[1].Filename != "b.txt" {
		t.Fatalf("atts[1] = %+v, want /tmp/b.txt with basename filename", atts[1])
	}
}

func TestClientCloseUnblocksDetachedGrandchildPipes(t *testing.T) {
	pidFile := filepath.Join(t.TempDir(), "grandchild.pid")
	// Spawn a child that forks a detached grandchild in a new session holding
	// stdout/stderr open. Write the PID from inside the detached session so
	// Close() only runs after setsid() has moved it out of the parent's pgid.
	script := fmt.Sprintf(`setsid sh -c 'echo $$ > %q; exec sleep 30' & sleep 0.5`, pidFile)
	client := NewClient([]string{"sh", "-c", script})
	if err := client.Start(context.Background()); err != nil {
		t.Fatalf("Start: %v", err)
	}
	t.Cleanup(func() {
		if raw, err := os.ReadFile(pidFile); err == nil {
			if pid, err := strconv.Atoi(strings.TrimSpace(string(raw))); err == nil && pid > 0 {
				_ = syscall.Kill(-pid, syscall.SIGKILL)
				_ = syscall.Kill(pid, syscall.SIGKILL)
			}
		}
	})

	// Wait until the detached grandchild has written its PID file.
	var grandchildPID int
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if raw, err := os.ReadFile(pidFile); err == nil {
			if pid, err := strconv.Atoi(strings.TrimSpace(string(raw))); err == nil && pid > 0 {
				grandchildPID = pid
				break
			}
		}
		time.Sleep(10 * time.Millisecond)
	}
	if grandchildPID == 0 {
		t.Fatal("detached grandchild did not write pid file")
	}

	done := make(chan error, 1)
	go func() {
		done <- client.Close()
	}()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("Close: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("Client.Close() hung on inherited stdout/stderr pipes held by grandchild")
	}
}

type endlessBytesReader struct {
	remaining int
}

func (r *endlessBytesReader) Read(p []byte) (int, error) {
	if r.remaining <= 0 {
		return 0, errors.New("unexpected EOF")
	}
	n := len(p)
	if n > r.remaining {
		n = r.remaining
	}
	for i := 0; i < n; i++ {
		p[i] = 'x'
	}
	r.remaining -= n
	return n, nil
}

func TestClientReadLoopPropagatesErrTooLong(t *testing.T) {
	c := NewClient([]string{"unused"})
	ch := make(chan rpcResponse, 1)
	c.mu.Lock()
	c.pending["1"] = ch
	c.mu.Unlock()

	done := make(chan struct{})
	go c.readLoop(&endlessBytesReader{remaining: maxReadLineBytes + 1024}, done, nil)

	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("readLoop did not exit after oversized token")
	}

	select {
	case resp := <-ch:
		if !errors.Is(resp.err, bufio.ErrTooLong) {
			t.Fatalf("expected bufio.ErrTooLong, got %v", resp.err)
		}
	default:
		t.Fatal("expected pending request to receive scanner error")
	}
}

func TestSlowOnUpdateDoesNotBlockRPCResponse(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	c := NewClient([]string{"unused"}, WithOnUpdate(func(_ string, _ map[string]any) {
		select {
		case <-started:
		default:
			close(started)
		}
		<-release
	}))

	pr, pw := io.Pipe()
	done := make(chan struct{})
	go c.readLoop(pr, done, nil)

	ch := make(chan rpcResponse, 1)
	c.mu.Lock()
	c.pending["42"] = ch
	c.mu.Unlock()

	// Emit a session/update notification that blocks onUpdate, then an RPC response.
	_, _ = io.WriteString(pw, `{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s1","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"hi"}}}}`+"\n")
	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("onUpdate did not start")
	}

	_, _ = io.WriteString(pw, `{"jsonrpc":"2.0","id":42,"result":{"ok":true}}`+"\n")
	select {
	case resp := <-ch:
		if resp.err != nil {
			t.Fatalf("unexpected RPC error: %v", resp.err)
		}
		if got, _ := resp.result["ok"].(bool); !got {
			t.Fatalf("unexpected RPC result: %v", resp.result)
		}
	case <-time.After(1 * time.Second):
		close(release)
		_ = pw.Close()
		<-done
		t.Fatal("slow onUpdate blocked RPC response delivery on readLoop")
	}

	// Clean shutdown: release onUpdate and close pipe.
	close(release)
	_ = pw.Close()
	<-done
	_ = c.Close()
}

func TestTailRingWraparoundAndTruncate(t *testing.T) {
	r := newTailRing(8)
	if got := r.tailString(8); got != "" {
		t.Fatalf("empty = %q", got)
	}
	r.write([]byte("abcd"))
	if got := r.tailString(8); got != "abcd" {
		t.Fatalf("partial = %q, want abcd", got)
	}
	r.write([]byte("efghij")) // wraps: cdefghij
	if got := r.tailString(8); got != "cdefghij" {
		t.Fatalf("wrapped = %q, want cdefghij", got)
	}
	if got := r.tailString(3); got != "hij" {
		t.Fatalf("tail(3) = %q, want hij", got)
	}
	r.write([]byte("0123456789")) // larger than cap: 23456789
	if got := r.tailString(8); got != "23456789" {
		t.Fatalf("oversized = %q, want 23456789", got)
	}
}

func TestSummaryTextBoundedEncoding(t *testing.T) {
	huge := strings.Repeat("a", 2*1024*1024)
	update := map[string]any{
		"rawOutput": map[string]any{
			"a": "hello",
			"b": huge,
		},
	}
	got := summaryText(update)
	if len([]rune(got)) != summaryCapChars {
		t.Fatalf("got %d runes, want %d", len([]rune(got)), summaryCapChars)
	}
	if !strings.HasPrefix(got, `{"a":"hello","b":"aaa`) {
		t.Fatalf("unexpected prefix: %q", got[:min(40, len(got))])
	}
}
