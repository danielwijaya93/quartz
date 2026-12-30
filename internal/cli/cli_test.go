package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/danielwijaya93/quartz/internal/auth"
	"github.com/danielwijaya93/quartz/internal/core"
)

type mockLLM struct {
	deltas    []string
	resp      core.CompletionResponse
	err       error
	lastReq   core.CompletionRequest
	callCount int
}

func (m *mockLLM) Complete(ctx context.Context, req core.CompletionRequest, onDelta func(text string)) (core.CompletionResponse, error) {
	m.callCount++
	m.lastReq = req
	if m.err != nil {
		return core.CompletionResponse{}, m.err
	}
	for _, d := range m.deltas {
		if onDelta != nil {
			onDelta(d)
		}
	}
	return m.resp, nil
}

type mockACP struct {
	text      string
	sessionID string
	err       error
	lastID    string
	lastCwd   string
}

func (m *mockACP) RunPrompt(
	ctx context.Context,
	acpSessionID string,
	cwd string,
	blocks []core.ACPBlock,
	model string,
	thoughtLevel string,
	mode string,
	onText func(string),
	onThinking func(string),
	onTool func(id, title, status string),
) (core.ACPTurnResult, error) {
	m.lastID = acpSessionID
	m.lastCwd = cwd
	if m.err != nil {
		return core.ACPTurnResult{}, m.err
	}
	if onText != nil && m.text != "" {
		onText(m.text)
	}
	return core.ACPTurnResult{
		Text:      m.text,
		SessionID: m.sessionID,
		Cwd:       cwd,
	}, nil
}

func TestRunHeadlessStreamingAndPersistence(t *testing.T) {
	tmp := t.TempDir()
	sessionsDir := filepath.Join(tmp, "sessions")
	settingsPath := filepath.Join(tmp, "settings.json")

	llm := &mockLLM{
		deltas: []string{"Hello, ", "world!"},
		resp: core.CompletionResponse{
			Text: "Hello, world!",
			Usage: core.Usage{
				InputTokens:  12,
				OutputTokens: 5,
			},
		},
	}

	var stdout, stderr bytes.Buffer
	code := runHeadlessWith(
		[]string{"-p", "say hi", "--provider", "openai", "--model", "gpt-4.1", "--effort", "low", "--cwd", tmp},
		&stdout,
		&stderr,
		strings.NewReader(""),
		headlessDeps{
			provider:     llm,
			sessionsDir:  sessionsDir,
			settingsPath: settingsPath,
		},
	)
	if code != 0 {
		t.Fatalf("expected exit 0, got %d; stderr=%s", code, stderr.String())
	}
	if got := stdout.String(); got != "Hello, world!\n" {
		t.Fatalf("unexpected stdout: %q", got)
	}
	stderrStr := stderr.String()
	if !strings.HasPrefix(stderrStr, "session: ") {
		t.Fatalf("expected session ID on stderr, got %q", stderrStr)
	}
	sessionID := strings.TrimSpace(strings.TrimPrefix(stderrStr, "session: "))
	if sessionID == "" {
		t.Fatal("empty session ID")
	}

	s, msgs, err := core.LoadSession(sessionID, sessionsDir)
	if err != nil {
		t.Fatalf("load persisted session: %v", err)
	}
	if s.Provider != "openai" || s.Model != "gpt-4.1" || s.Effort != "low" {
		t.Fatalf("unexpected session model config: %s/%s (%s)", s.Provider, s.Model, s.Effort)
	}
	if len(msgs) != 2 {
		t.Fatalf("expected 2 messages, got %d", len(msgs))
	}
	if msgs[0].Role != core.RoleUser || msgs[0].TextContent() != "say hi" {
		t.Fatalf("unexpected user message: %+v", msgs[0])
	}
	if msgs[1].Role != core.RoleAssistant || msgs[1].TextContent() != "Hello, world!" {
		t.Fatalf("unexpected assistant message: %+v", msgs[1])
	}
	if s.LastUsage["input_tokens"] != 12 || s.LastUsage["output_tokens"] != 5 {
		t.Fatalf("unexpected persisted usage: %+v", s.LastUsage)
	}
}

func TestRunHeadlessJSONAndResume(t *testing.T) {
	tmp := t.TempDir()
	sessionsDir := filepath.Join(tmp, "sessions")
	settingsPath := filepath.Join(tmp, "settings.json")

	llm1 := &mockLLM{
		deltas: []string{"First ", "reply"},
		resp: core.CompletionResponse{
			Text: "First reply",
			Usage: core.Usage{
				InputTokens:  10,
				OutputTokens: 3,
				CachedTokens: 2,
			},
		},
	}

	var out1, err1 bytes.Buffer
	code := runHeadlessWith(
		[]string{"-p", "turn one", "--json", "--model", "test-model"},
		&out1,
		&err1,
		nil,
		headlessDeps{
			provider:     llm1,
			sessionsDir:  sessionsDir,
			settingsPath: settingsPath,
		},
	)
	if code != 0 {
		t.Fatalf("turn 1 exit %d; stderr=%s", code, err1.String())
	}

	var parsed HeadlessJSONOutput
	if err := json.Unmarshal(out1.Bytes(), &parsed); err != nil {
		t.Fatalf("invalid json output %q: %v", out1.String(), err)
	}
	if parsed.SessionID == "" || parsed.Text != "First reply" {
		t.Fatalf("unexpected json output: %+v", parsed)
	}
	if parsed.Usage.InputTokens != 10 || parsed.Usage.OutputTokens != 3 || parsed.Usage.CachedTokens != 2 {
		t.Fatalf("unexpected json usage: %+v", parsed.Usage)
	}

	// Resume session with stdin piping via "-p -".
	llm2 := &mockLLM{
		resp: core.CompletionResponse{
			Text: "Second reply",
			Usage: core.Usage{
				InputTokens:  20,
				OutputTokens: 4,
			},
		},
	}
	var out2, err2 bytes.Buffer
	code = runHeadlessWith(
		[]string{"-p", "-", "--resume", parsed.SessionID, "--json"},
		&out2,
		&err2,
		strings.NewReader("turn two\n"),
		headlessDeps{
			provider:     llm2,
			sessionsDir:  sessionsDir,
			settingsPath: settingsPath,
		},
	)
	if code != 0 {
		t.Fatalf("turn 2 exit %d; stderr=%s", code, err2.String())
	}
	if strings.Contains(err2.String(), "session: ") {
		t.Fatalf("did not expect new session announcement on resume, got %q", err2.String())
	}
	if len(llm2.lastReq.Messages) != 4 {
		t.Fatalf("expected 4 messages passed to resumed turn (1 system + 3 history), got %d", len(llm2.lastReq.Messages))
	}
	if llm2.lastReq.Messages[0].Role != core.RoleSystem {
		t.Fatalf("expected leading system message, got %q", llm2.lastReq.Messages[0].Role)
	}
	var parsed2 HeadlessJSONOutput
	if err := json.Unmarshal(out2.Bytes(), &parsed2); err != nil {
		t.Fatalf("invalid json output 2: %v", err)
	}
	if parsed2.SessionID != parsed.SessionID || parsed2.Text != "Second reply" {
		t.Fatalf("unexpected resumed json output: %+v", parsed2)
	}
}

func TestRunHeadlessACPMode(t *testing.T) {
	tmp := t.TempDir()
	sessionsDir := filepath.Join(tmp, "sessions")
	settingsPath := filepath.Join(tmp, "settings.json")

	acpMock := &mockACP{
		text:      "ACP hello",
		sessionID: "acp-sess-123",
	}

	var stdout, stderr bytes.Buffer
	code := runHeadlessWith(
		[]string{"-p", "hi acp", "--acp", "--json"},
		&stdout,
		&stderr,
		nil,
		headlessDeps{
			acpRunner:    acpMock,
			sessionsDir:  sessionsDir,
			settingsPath: settingsPath,
		},
	)
	if code != 0 {
		t.Fatalf("expected exit 0, got %d; stderr=%s", code, stderr.String())
	}
	var parsed HeadlessJSONOutput
	if err := json.Unmarshal(stdout.Bytes(), &parsed); err != nil {
		t.Fatalf("invalid json output %q: %v", stdout.String(), err)
	}
	if parsed.Text != "ACP hello" {
		t.Fatalf("unexpected acp text: %q", parsed.Text)
	}
	s, _, err := core.LoadSession(parsed.SessionID, sessionsDir)
	if err != nil {
		t.Fatalf("load session: %v", err)
	}
	if s.ACPSessionID != "acp-sess-123" {
		t.Fatalf("expected acp_session_id acp-sess-123, got %q", s.ACPSessionID)
	}
}

func TestRunSubcommandSessions(t *testing.T) {
	tmp := t.TempDir()
	sessionsDir := filepath.Join(tmp, "sessions")
	t.Setenv("SESSION_DIR", sessionsDir)

	s, err := core.CreateSession(tmp, sessionsDir, core.WithSessionID("sess-alpha"), core.WithModelConfig("openai", "gpt-4.1", "medium"))
	if err != nil {
		t.Fatalf("create session: %v", err)
	}
	if err := s.SaveMessages([]core.Message{
		core.TextMessage(core.RoleUser, "hello there"),
		core.TextMessage(core.RoleAssistant, "general kenobi"),
	}, false); err != nil {
		t.Fatalf("save messages: %v", err)
	}

	var stdout, stderr bytes.Buffer
	if code := RunSubcommand("sessions", []string{"list"}, &stdout, &stderr); code != 0 {
		t.Fatalf("sessions list failed: %d %s", code, stderr.String())
	}
	if !strings.Contains(stdout.String(), "sess-alpha") || !strings.Contains(stdout.String(), "hello there") {
		t.Fatalf("unexpected list output: %q", stdout.String())
	}

	stdout.Reset()
	stderr.Reset()
	if code := RunSubcommand("sessions", []string{"show", "sess-alpha"}, &stdout, &stderr); code != 0 {
		t.Fatalf("sessions show failed: %d %s", code, stderr.String())
	}
	if !strings.Contains(stdout.String(), "general kenobi") || !strings.Contains(stdout.String(), "openai/gpt-4.1") {
		t.Fatalf("unexpected show output: %q", stdout.String())
	}

	stdout.Reset()
	stderr.Reset()
	if code := RunSubcommand("sessions", []string{"delete", "sess-alpha"}, &stdout, &stderr); code != 0 {
		t.Fatalf("sessions delete failed: %d %s", code, stderr.String())
	}
	if _, err := os.Stat(filepath.Join(sessionsDir, "sess-alpha.jsonl")); !os.IsNotExist(err) {
		t.Fatalf("expected session file deleted, stat err=%v", err)
	}

	stdout.Reset()
	stderr.Reset()
	if code := RunSubcommand("sessions", []string{"delete", "../escape"}, &stdout, &stderr); code != 2 {
		t.Fatalf("expected exit 2 for traversal id, got %d", code)
	}
}

func TestRunSubcommandAuth(t *testing.T) {
	tmp := t.TempDir()
	authPath := filepath.Join(tmp, "auth.json")
	t.Setenv("QUARTZ_AUTH_FILE", authPath)

	var stdout, stderr bytes.Buffer
	if code := RunSubcommand("auth", []string{"list"}, &stdout, &stderr); code != 0 {
		t.Fatalf("auth list failed: %d %s", code, stderr.String())
	}
	if !strings.Contains(stdout.String(), "No stored credentials") {
		t.Fatalf("unexpected empty auth list: %q", stdout.String())
	}

	stdout.Reset()
	if code := RunSubcommand("auth", []string{"set", "custom", "sk-secret", "--base-url", "https://example.com/v1"}, &stdout, &stderr); code != 0 {
		t.Fatalf("auth set failed: %d %s", code, stderr.String())
	}
	info, err := os.Stat(authPath)
	if err != nil {
		t.Fatalf("stat auth.json: %v", err)
	}
	if mode := info.Mode().Perm(); mode != 0o600 {
		t.Fatalf("expected 0600 perms on auth.json, got %o", mode)
	}

	stdout.Reset()
	if code := RunSubcommand("auth", []string{"list"}, &stdout, &stderr); code != 0 {
		t.Fatalf("auth list failed: %d %s", code, stderr.String())
	}
	if !strings.Contains(stdout.String(), "custom") || !strings.Contains(stdout.String(), "https://example.com/v1") {
		t.Fatalf("unexpected auth list: %q", stdout.String())
	}
	if strings.Contains(stdout.String(), "sk-secret") {
		t.Fatalf("auth list must not print raw api key: %q", stdout.String())
	}

	stdout.Reset()
	if code := RunSubcommand("auth", []string{"delete", "custom"}, &stdout, &stderr); code != 0 {
		t.Fatalf("auth delete failed: %d %s", code, stderr.String())
	}
	stdout.Reset()
	if code := RunSubcommand("auth", []string{"delete", "custom"}, &stdout, &stderr); code != 1 {
		t.Fatalf("expected exit 1 deleting missing provider, got %d", code)
	}
}

func TestRunSubcommandConfig(t *testing.T) {
	tmp := t.TempDir()
	cfgPath := filepath.Join(tmp, "config.json")
	t.Setenv("QUARTZ_CONFIG_FILE", cfgPath)

	var stdout, stderr bytes.Buffer
	if code := RunSubcommand("config", []string{"set", "provider", "openrouter"}, &stdout, &stderr); code != 0 {
		t.Fatalf("config set provider failed: %d %s", code, stderr.String())
	}
	if code := RunSubcommand("config", []string{"set", "model", "anthropic/claude-sonnet-4"}, &stdout, &stderr); code != 0 {
		t.Fatalf("config set model failed: %d %s", code, stderr.String())
	}
	if code := RunSubcommand("config", []string{"set", "effort", "high"}, &stdout, &stderr); code != 0 {
		t.Fatalf("config set effort failed: %d %s", code, stderr.String())
	}

	stdout.Reset()
	if code := RunSubcommand("config", []string{"show"}, &stdout, &stderr); code != 0 {
		t.Fatalf("config show failed: %d %s", code, stderr.String())
	}
	out := stdout.String()
	if !strings.Contains(out, "provider: openrouter") ||
		!strings.Contains(out, "model: anthropic/claude-sonnet-4") ||
		!strings.Contains(out, "effort: high") {
		t.Fatalf("unexpected config show: %q", out)
	}

	if code := RunSubcommand("config", []string{"set", "effort", "turbo"}, &stdout, &stderr); code != 2 {
		t.Fatalf("expected exit 2 for invalid effort, got %d", code)
	}
	if code := RunSubcommand("config", []string{"set", "unknown", "val"}, &stdout, &stderr); code != 2 {
		t.Fatalf("expected exit 2 for unknown key, got %d", code)
	}
}

func TestHandleSlashCommands(t *testing.T) {
	tmp := t.TempDir()
	sessionsDir := filepath.Join(tmp, "sessions")
	sess, err := core.CreateSession(tmp, sessionsDir, core.WithSessionID("slash-sess"))
	if err != nil {
		t.Fatalf("create session: %v", err)
	}
	if err := sess.SaveMessages([]core.Message{core.TextMessage(core.RoleUser, "saved")}, false); err != nil {
		t.Fatalf("save msg: %v", err)
	}

	var changed string
	sctx := &SlashContext{
		Session:     sess,
		Provider:    "openai",
		Model:       "gpt-4.1",
		Effort:      "medium",
		Cwd:         tmp,
		SessionsDir: sessionsDir,
		Messages: []core.Message{
			core.TextMessage(core.RoleUser, "early context: "+strings.Repeat("a", 8_000)),
			core.TextMessage(core.RoleAssistant, "recent reply: "+strings.Repeat("b", 140_000)),
		},
		LastUsage: core.Usage{InputTokens: 50, OutputTokens: 25},
		LLM: &mockLLM{
			resp: core.CompletionResponse{Text: "## Goal\nSummarized."},
		},
		OnModelChange: func(p, m string) {
			changed = p + "/" + m
		},
	}

	// Non-slash
	if handled, _, _ := HandleSlashCommand("just a prompt", sctx); handled {
		t.Fatal("expected non-slash not handled")
	}

	// /help
	handled, out, exit := HandleSlashCommand("/help", sctx)
	if !handled || exit || !strings.Contains(out, "/model") || !strings.Contains(out, "/compact") {
		t.Fatalf("unexpected /help: handled=%v exit=%v out=%q", handled, exit, out)
	}

	// /model
	handled, out, exit = HandleSlashCommand("/model openrouter/anthropic/claude-sonnet-4", sctx)
	if !handled || exit || sctx.Provider != "openrouter" || sctx.Model != "anthropic/claude-sonnet-4" {
		t.Fatalf("unexpected /model: handled=%v exit=%v p=%s m=%s out=%q", handled, exit, sctx.Provider, sctx.Model, out)
	}
	if changed != "openrouter/anthropic/claude-sonnet-4" {
		t.Fatalf("OnModelChange not called: %q", changed)
	}

	// /effort
	handled, out, exit = HandleSlashCommand("/effort max", sctx)
	if !handled || exit || sctx.Effort != "max" {
		t.Fatalf("unexpected /effort: handled=%v exit=%v effort=%s out=%q", handled, exit, sctx.Effort, out)
	}
	_, out, _ = HandleSlashCommand("/effort invalid", sctx)
	if !strings.Contains(out, "Invalid effort") {
		t.Fatalf("expected invalid effort message, got %q", out)
	}

	// /status
	handled, out, exit = HandleSlashCommand("/status", sctx)
	if !handled || exit || !strings.Contains(out, "slash-sess") || !strings.Contains(out, "in=50 out=25") {
		t.Fatalf("unexpected /status: %q", out)
	}

	// /sessions
	handled, out, exit = HandleSlashCommand("/sessions", sctx)
	if !handled || exit || !strings.Contains(out, "slash-sess") {
		t.Fatalf("unexpected /sessions: %q", out)
	}

	// /compact
	handled, out, exit = HandleSlashCommand("/compact", sctx)
	if !handled || exit || !strings.Contains(out, "Compacted") {
		t.Fatalf("unexpected /compact: %q", out)
	}

	// /clear
	handled, out, exit = HandleSlashCommand("/clear", sctx)
	if !handled || exit || len(sctx.Messages) != 0 || sctx.LastUsage.InputTokens != 0 {
		t.Fatalf("unexpected /clear: handled=%v msgs=%d out=%q", handled, len(sctx.Messages), out)
	}

	// /exit and /quit
	if handled, _, exit := HandleSlashCommand("/exit", sctx); !handled || !exit {
		t.Fatalf("expected /exit to signal exit")
	}
	if handled, _, exit := HandleSlashCommand("/quit", sctx); !handled || !exit {
		t.Fatalf("expected /quit to signal exit")
	}
}

func TestHandleSlashCommandsParity(t *testing.T) {
	tmp := t.TempDir()
	sessionsDir := filepath.Join(tmp, "sessions")
	authPath := filepath.Join(tmp, "auth.json")
	cfgPath := filepath.Join(tmp, "config.json")
	attachFile := filepath.Join(tmp, "note.txt")
	if err := os.WriteFile(attachFile, []byte("hi"), 0o644); err != nil {
		t.Fatal(err)
	}

	sess, err := core.CreateSession(tmp, sessionsDir, core.WithSessionID("parity-sess"))
	if err != nil {
		t.Fatal(err)
	}
	if err := sess.SaveMessages([]core.Message{core.TextMessage(core.RoleUser, "hello")}, false); err != nil {
		t.Fatal(err)
	}

	verbose := false
	trace := false
	var resetCalled bool
	var renamedTo string
	var attachedPath string

	sctx := &SlashContext{
		Session:      sess,
		Provider:     "openai",
		Model:        "gpt-4.1",
		Effort:       "medium",
		Cwd:          tmp,
		SessionsDir:  sessionsDir,
		SettingsPath: cfgPath,
		AuthStore:    auth.NewStore(authPath),
		SystemPrompt: func() string { return "SYS PROMPT TEST" },
		BgJobs:       func() string { return "job-1 running" },
		MCPStatus:    func() string { return "mcp-alpha [enabled]" },
		OnReset:      func() { resetCalled = true },
		OnRename:     func(name string) { renamedTo = name },
		OnAttach:     func(path string) { attachedPath = path },
		Verbose:      &verbose,
		Trace:        &trace,
		Messages:     []core.Message{core.TextMessage(core.RoleUser, "hello")},
		LastUsage:    core.Usage{InputTokens: 100, OutputTokens: 20, CachedTokens: 10},
	}

	// /login and /logout with 0600 perms
	handled, out, exit := HandleSlashCommand("/login openrouter sk-test-123", sctx)
	if !handled || exit || !strings.Contains(out, "Saved credentials for openrouter") {
		t.Fatalf("unexpected /login: %v %v %q", handled, exit, out)
	}
	info, err := os.Stat(authPath)
	if err != nil || info.Mode().Perm() != 0o600 {
		t.Fatalf("expected auth.json 0600, err=%v mode=%v", err, info.Mode().Perm())
	}
	_, out, _ = HandleSlashCommand("/logout openrouter", sctx)
	if !strings.Contains(out, "Removed stored credentials for openrouter") {
		t.Fatalf("unexpected /logout: %q", out)
	}

	// /settings list, set, reset
	_, out, _ = HandleSlashCommand("/settings list", sctx)
	if !strings.Contains(out, "reserve_tokens:") || !strings.Contains(out, "theme:") {
		t.Fatalf("unexpected /settings list: %q", out)
	}
	_, out, _ = HandleSlashCommand("/settings set progress_every 5", sctx)
	if !strings.Contains(out, "Saved. progress_every = 5.") {
		t.Fatalf("unexpected /settings set: %q", out)
	}
	_, out, _ = HandleSlashCommand("/settings reset", sctx)
	if !strings.Contains(out, "Reset all settings to defaults") {
		t.Fatalf("unexpected /settings reset: %q", out)
	}

	// /theme
	_, out, _ = HandleSlashCommand("/theme nord", sctx)
	if sctx.Theme != "nord" || !strings.Contains(out, "theme = nord") {
		t.Fatalf("unexpected /theme: theme=%q out=%q", sctx.Theme, out)
	}

	// /mcp, /session, /continue, /rename, /usage, /prompt, /scratch, /attach
	_, out, _ = HandleSlashCommand("/mcp", sctx)
	if !strings.Contains(out, "mcp-alpha") {
		t.Fatalf("unexpected /mcp: %q", out)
	}
	_, out, _ = HandleSlashCommand("/session", sctx)
	if !strings.Contains(out, "parity-sess") {
		t.Fatalf("unexpected /session: %q", out)
	}
	_, out, _ = HandleSlashCommand("/continue", sctx)
	if !strings.Contains(out, "parity-sess") {
		t.Fatalf("unexpected /continue: %q", out)
	}
	_, out, _ = HandleSlashCommand("/rename my-chat", sctx)
	if renamedTo != "my-chat" || !strings.Contains(out, "my-chat") {
		t.Fatalf("unexpected /rename: renamedTo=%q out=%q", renamedTo, out)
	}
	_, out, _ = HandleSlashCommand("/usage", sctx)
	if !strings.Contains(out, "100 in / 20 out / 10 cached") {
		t.Fatalf("unexpected /usage: %q", out)
	}
	_, out, _ = HandleSlashCommand("/prompt", sctx)
	if out != "SYS PROMPT TEST" {
		t.Fatalf("unexpected /prompt: %q", out)
	}
	_, out, _ = HandleSlashCommand("/scratch", sctx)
	if !strings.Contains(out, "parity-sess") {
		t.Fatalf("unexpected /scratch: %q", out)
	}
	_, out, _ = HandleSlashCommand("/attach note.txt", sctx)
	if attachedPath != attachFile || !strings.Contains(out, "Attached:") {
		t.Fatalf("unexpected /attach: path=%q out=%q", attachedPath, out)
	}

	// /helpers, /jobs, /schedule, /cron, /todo, /trace, /verbose, /diff
	_, out, _ = HandleSlashCommand("/helpers", sctx)
	if !strings.Contains(out, "bash(") {
		t.Fatalf("unexpected /helpers: %q", out)
	}
	_, out, _ = HandleSlashCommand("/jobs", sctx)
	if !strings.Contains(out, "job-1 running") {
		t.Fatalf("unexpected /jobs: %q", out)
	}
	_, out, _ = HandleSlashCommand("/schedule", sctx)
	if !strings.Contains(out, "No active schedules") {
		t.Fatalf("unexpected /schedule: %q", out)
	}
	_, out, _ = HandleSlashCommand("/cron", sctx)
	if !strings.Contains(out, "No active schedules") {
		t.Fatalf("unexpected /cron: %q", out)
	}
	_, out, _ = HandleSlashCommand("/todo", sctx)
	if !strings.Contains(out, "No active todo list") {
		t.Fatalf("unexpected /todo: %q", out)
	}
	_, out, _ = HandleSlashCommand("/trace on", sctx)
	if !trace || !strings.Contains(out, "on") {
		t.Fatalf("unexpected /trace on: trace=%v out=%q", trace, out)
	}
	_, out, _ = HandleSlashCommand("/verbose on", sctx)
	if !verbose || !strings.Contains(out, "on") {
		t.Fatalf("unexpected /verbose on: verbose=%v out=%q", verbose, out)
	}
	_, out, _ = HandleSlashCommand("/diff", sctx)
	if out == "" {
		t.Fatal("expected non-empty /diff output")
	}

	// /reset
	_, out, _ = HandleSlashCommand("/reset", sctx)
	if !resetCalled || len(sctx.Messages) != 0 {
		t.Fatalf("unexpected /reset: resetCalled=%v msgs=%d out=%q", resetCalled, len(sctx.Messages), out)
	}

	// /help mentions all 25 commands
	_, helpOut, _ := HandleSlashCommand("/help", sctx)
	for _, cmd := range []string{
		"/login", "/logout", "/model", "/effort", "/settings", "/theme", "/mcp",
		"/session", "/continue", "/rename", "/usage", "/compact", "/prompt",
		"/reset", "/scratch", "/attach", "/helpers", "/jobs", "/schedule",
		"/todo", "/trace", "/verbose", "/diff", "/help", "/exit",
	} {
		if !strings.Contains(helpOut, cmd) {
			t.Errorf("/help missing command %s", cmd)
		}
	}
}
