package tui

import (
	"bytes"
	"context"
	"strings"
	"testing"
	"time"

	"github.com/danielwijaya93/quartz/internal/background"
	"github.com/danielwijaya93/quartz/internal/core"
)

func TestDockNonTTYReplayAndTurn(t *testing.T) {
	var out, errBuf bytes.Buffer
	in := strings.NewReader("!echo shell-ok\nhello world\n/exit\n")

	var gotInput string
	err := Run(context.Background(), AppConfig{
		Version:     "0.1.0",
		Cwd:         t.TempDir(),
		Theme:       "quartz-teal",
		ModelLabel:  func() string { return "claude-test" },
		EffortLabel: func() string { return "high" },
		SessionID:   func() string { return "sess-123" },
		InitialMessages: []core.Message{
			core.TextMessage(core.RoleUser, "previous question"),
			core.TextMessage(core.RoleAssistant, "previous answer"),
			core.TextMessage(core.RoleUser, "[bash-done pid:1 exit:0 duration:0.1s]"),
		},
		RunTurn: func(ctx context.Context, input string, obs *core.TurnObserver) (string, error) {
			gotInput = input
			if obs != nil && obs.OnToolCall != nil {
				obs.OnToolCall("bash", "ls")
			}
			return "**assistant reply**", nil
		},
		In:  in,
		Out: &out,
		Err: &errBuf,
	})
	if err != nil {
		t.Fatalf("Run: %v", err)
	}

	rendered := StripANSI(out.String())
	if !strings.Contains(rendered, "previous question") || !strings.Contains(rendered, "previous answer") {
		t.Fatalf("expected replayed messages in output:\n%s", rendered)
	}
	if strings.Contains(rendered, "[bash-done") {
		t.Fatalf("expected harness notice filtered from replay:\n%s", rendered)
	}
	if !strings.Contains(rendered, "shell-ok") {
		t.Fatalf("expected !echo output in scrollback:\n%s", rendered)
	}
	if gotInput != "hello world" {
		t.Fatalf("expected RunTurn input 'hello world', got %q", gotInput)
	}
	if !strings.Contains(rendered, "assistant reply") {
		t.Fatalf("expected assistant reply in output:\n%s", rendered)
	}
}

func TestDockThemeSwitchingAndFrameRender(t *testing.T) {
	var out bytes.Buffer
	var changed string
	bg := background.NewManager()
	defer bg.Close()

	dock := NewNativeDock(AppConfig{
		Version:     "0.1.0",
		Cwd:         t.TempDir(),
		Theme:       "quartz-ansi",
		ModelLabel:  func() string { return "gpt-test" },
		EffortLabel: func() string { return "medium" },
		UsageInfo:   func() (int, int) { return 12400, 1000000 },
		OnThemeChange: func(theme string) {
			changed = theme
		},
		BgManager: bg,
		In:        strings.NewReader(""),
		Out:       &out,
	})

	dock.dispatchSlashInteractive(context.Background(), "/theme quartz-violet")
	if dock.Theme() != "quartz-violet" || changed != "quartz-violet" {
		t.Fatalf("expected theme quartz-violet, got %q (callback %q)", dock.Theme(), changed)
	}

	// Open theme picker via /theme with no arg and confirm via Enter.
	dock.dispatchSlashInteractive(context.Background(), "/theme")
	if dock.modal == nil {
		t.Fatal("expected theme picker modal to open")
	}
	frame := dock.ComposeFrame(80)
	if len(frame.Lines) < 5 {
		t.Fatalf("expected modal dock frame lines, got %d", len(frame.Lines))
	}
	// Move down to another theme and live-preview.
	dock.handleEvent(context.Background(), KeyEvent{Key: "down"})
	if dock.Theme() == "quartz-violet" {
		t.Fatal("expected live theme preview change on Down arrow")
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "enter"})
	if dock.modal != nil {
		t.Fatal("expected modal closed after Enter")
	}

	// Verify banner includes model, effort, and usage tokens.
	idleFrame := dock.ComposeFrame(80)
	joined := StripANSI(strings.Join(idleFrame.Lines, "\n"))
	if !strings.Contains(joined, "gpt-test") || !strings.Contains(joined, "medium") {
		t.Fatalf("expected model and effort in banner:\n%s", joined)
	}
}

func TestDockCtrlCBehaviorAndBgCount(t *testing.T) {
	var out bytes.Buffer
	bg := background.NewManager()
	defer bg.Close()
	if _, err := bg.Start(context.Background(), "sleep 5", ""); err != nil {
		t.Fatalf("bg.Start: %v", err)
	}

	dock := NewNativeDock(AppConfig{
		Cwd:        t.TempDir(),
		ModelLabel: func() string { return "m" },
		BgManager:  bg,
		In:         strings.NewReader(""),
		Out:        &out,
	})

	// Banner should show 1 bg job.
	frame := dock.ComposeFrame(80)
	joined := StripANSI(strings.Join(frame.Lines, "\n"))
	if !strings.Contains(joined, "1 bg") {
		t.Fatalf("expected '1 bg' in banner:\n%s", joined)
	}

	// First Ctrl+C with draft clears draft.
	dock.editor.SetText("hello draft")
	dock.handleCtrlC()
	if dock.editor.Text() != "" || dock.exiting {
		t.Fatalf("expected draft cleared without exiting")
	}

	// First Ctrl+C on empty idle prompt warns; second exits.
	dock.handleCtrlC()
	if dock.exiting {
		t.Fatal("single Ctrl+C should not exit")
	}
	dock.lastIdleCtrlC = time.Now()
	dock.handleCtrlC()
	if !dock.exiting {
		t.Fatal("double Ctrl+C within window should exit")
	}
}

func TestDockCommandPaletteAndShellCommand(t *testing.T) {
	var out bytes.Buffer
	dock := NewNativeDock(AppConfig{
		Cwd: t.TempDir(),
		In:  strings.NewReader(""),
		Out: &out,
	})

	dock.handleEvent(context.Background(), KeyEvent{Key: "ctrl+p", Ctrl: true})
	if dock.modal == nil || dock.modalKind != modalPalette {
		t.Fatal("expected Ctrl+P to open command palette")
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "escape"})
	if dock.modal != nil {
		t.Fatal("expected Escape to close command palette")
	}

	dock.handleEvent(context.Background(), KeyEvent{Key: "ctrl+shift+p", Ctrl: true, Shift: true})
	if dock.modal == nil || dock.modalKind != modalPalette {
		t.Fatal("expected Ctrl+Shift+P to open command palette")
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "escape"})

	shellOut := StripANSI(dock.runShellSync(context.Background(), "echo hi-from-shell", 80))
	if !strings.Contains(shellOut, "! echo hi-from-shell") || !strings.Contains(shellOut, "hi-from-shell") {
		t.Fatalf("unexpected shell output: %q", shellOut)
	}
}

func TestDockFreshStartupZeroHeader(t *testing.T) {
	var out, errBuf bytes.Buffer
	err := Run(context.Background(), AppConfig{
		Version: "2.0.0",
		Cwd:     t.TempDir(),
		Theme:   "quartz-ansi",
		In:      strings.NewReader("/exit\n"),
		Out:     &out,
		Err:     &errBuf,
	})
	if err != nil {
		t.Fatalf("Run: %v", err)
	}
	if got := StripANSI(out.String()); got != "" {
		t.Fatalf("expected ZERO header output on fresh startup, got %q", got)
	}
}

func TestDockInteractiveScreensAndPalette(t *testing.T) {
	var out bytes.Buffer
	var savedSettings SettingsValues
	var savedAuthProvider, savedAuthKey, deletedProvider string
	configured := map[string]bool{"openrouter": true}

	bg := background.NewManager()
	defer bg.Close()
	job, err := bg.Start(context.Background(), "echo done-tail", "")
	if err != nil {
		t.Fatalf("bg.Start: %v", err)
	}
	time.Sleep(150 * time.Millisecond)

	dock := NewNativeDock(AppConfig{
		Cwd:         t.TempDir(),
		Theme:       "quartz-ansi",
		ModelLabel:  func() string { return "muse-ember-1.1" },
		EffortLabel: func() string { return "max" },
		Models:      func() []string { return []string{"openrouter/gpt-5"} },
		Sessions:    func() []PickerOption { return []PickerOption{{ID: "s1", Label: "s1"}} },
		LoadSettings: func() SettingsValues {
			return DefaultSettingsValues()
		},
		SaveSettings: func(v SettingsValues) error {
			savedSettings = v
			return nil
		},
		ConfiguredProviders: func() map[string]bool { return configured },
		SaveAuth: func(p, k, _ string) error {
			savedAuthProvider, savedAuthKey = p, k
			configured[p] = true
			return nil
		},
		DeleteAuth: func(p string) (bool, error) {
			deletedProvider = p
			delete(configured, p)
			return true, nil
		},
		MCPServers: func() []MCPServerStatus {
			return []MCPServerStatus{{Name: "fs", Transport: "stdio", Enabled: true, Detail: "npx fs-server"}}
		},
		BgManager: bg,
		In:        strings.NewReader(""),
		Out:       &out,
	})

	// /settings cycles theme live & toggles notifications & saves.
	dock.dispatchSlashInteractive(context.Background(), "/settings")
	if dock.screen == nil {
		t.Fatal("expected /settings to open SettingsScreen")
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "right"})
	if dock.Theme() == "quartz-ansi" || savedSettings.Theme != dock.Theme() {
		t.Fatalf("expected live theme cycle and save, got dock=%q saved=%q", dock.Theme(), savedSettings.Theme)
	}
	// Move down to Notifications (index 2) and toggle.
	dock.handleEvent(context.Background(), KeyEvent{Key: "down"})
	dock.handleEvent(context.Background(), KeyEvent{Key: "down"})
	dock.handleEvent(context.Background(), KeyEvent{Key: " "})
	if savedSettings.Notifications {
		t.Fatal("expected Notifications toggled to false")
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "escape"})
	if dock.screen != nil {
		t.Fatal("expected Escape to close SettingsScreen")
	}

	// /login masks API key and saves via SaveAuth.
	dock.dispatchSlashInteractive(context.Background(), "/login")
	if dock.screen == nil {
		t.Fatal("expected /login to open LoginScreen")
	}
	// First provider is opencode-go.
	dock.handleEvent(context.Background(), KeyEvent{Key: "enter"})
	for _, r := range "sk-secret" {
		dock.handleEvent(context.Background(), KeyEvent{Key: string(r), Rune: r})
	}
	lines, _, _ := dock.screen.RenderWithCursor(80)
	renderedLogin := StripANSI(strings.Join(lines, "\n"))
	if strings.Contains(renderedLogin, "sk-secret") || !strings.Contains(renderedLogin, "•••••••••") {
		t.Fatalf("expected masked API key in LoginScreen, got:\n%s", renderedLogin)
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "enter"})
	if savedAuthProvider != "opencode-go" || savedAuthKey != "sk-secret" {
		t.Fatalf("unexpected SaveAuth call: provider=%q key=%q", savedAuthProvider, savedAuthKey)
	}

	// /logout deletes configured provider.
	dock.dispatchSlashInteractive(context.Background(), "/logout")
	if dock.modal == nil || dock.modalKind != modalLogout {
		t.Fatal("expected /logout to open logout picker")
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "enter"})
	if deletedProvider == "" {
		t.Fatal("expected DeleteAuth to be called on logout confirm")
	}

	// /continue and /session open session picker.
	for _, cmd := range []string{"/continue", "/session"} {
		dock.dispatchSlashInteractive(context.Background(), cmd)
		if dock.modal == nil || dock.modalKind != modalSessions {
			t.Fatalf("expected %s to open sessions picker", cmd)
		}
		dock.handleEvent(context.Background(), KeyEvent{Key: "escape"})
	}

	// /jobs shows completed job and prints tail on Enter.
	dock.dispatchSlashInteractive(context.Background(), "/jobs")
	if dock.screen == nil {
		t.Fatal("expected /jobs to open JobsScreen")
	}
	jLines, _, _ := dock.screen.RenderWithCursor(80)
	if !strings.Contains(StripANSI(strings.Join(jLines, "\n")), job.ID) {
		t.Fatalf("expected job #%s in JobsScreen", job.ID)
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "enter"})
	if dock.screen != nil {
		t.Fatal("expected JobsScreen to close after printing tail")
	}

	// /mcp shows configured MCP server.
	dock.dispatchSlashInteractive(context.Background(), "/mcp")
	if dock.screen == nil {
		t.Fatal("expected /mcp to open MCPScreen")
	}
	mLines, _, _ := dock.screen.RenderWithCursor(80)
	if !strings.Contains(StripANSI(strings.Join(mLines, "\n")), "fs") {
		t.Fatalf("expected MCP server 'fs' in MCPScreen")
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "escape"})

	// Command palette includes all required commands.
	dock.openCommandPalette()
	wantPalette := []string{
		"/model", "/effort", "/settings", "/theme", "/login", "/logout",
		"/continue", "/session", "/mcp", "/jobs", "/usage", "/compact",
		"/reset", "/diff", "/help", "/exit",
	}
	matchSet := map[string]bool{}
	for _, opt := range dock.modal.Matches() {
		matchSet[opt.ID] = true
	}
	for _, cmd := range wantPalette {
		if !matchSet[cmd] {
			t.Errorf("command palette missing %q", cmd)
		}
	}
}
