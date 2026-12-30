package tui

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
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

	// Open theme picker via /theme with no arg: verify ThemePickerScreen with live preview & revert on Esc.
	dock.dispatchSlashInteractive(context.Background(), "/theme")
	if _, ok := dock.screen.(*ThemePickerScreen); !ok {
		t.Fatalf("expected ThemePickerScreen to open, got %T", dock.screen)
	}
	frame := dock.ComposeFrame(80)
	if len(frame.Lines) < 5 {
		t.Fatalf("expected theme screen dock frame lines, got %d", len(frame.Lines))
	}
	// Move down to another theme and live-preview.
	dock.handleEvent(context.Background(), KeyEvent{Key: "down"})
	if dock.Theme() == "quartz-violet" {
		t.Fatal("expected live theme preview change on Down arrow")
	}
	// Esc reverts live preview back to quartz-violet.
	dock.handleEvent(context.Background(), KeyEvent{Key: "escape"})
	if dock.screen != nil {
		t.Fatal("expected ThemePickerScreen closed after Escape")
	}
	if dock.Theme() != "quartz-violet" {
		t.Fatalf("expected Esc to revert theme to quartz-violet, got %q", dock.Theme())
	}
	// Re-open, move down, and confirm via Enter.
	dock.dispatchSlashInteractive(context.Background(), "/theme")
	dock.handleEvent(context.Background(), KeyEvent{Key: "down"})
	previewed := dock.Theme()
	dock.handleEvent(context.Background(), KeyEvent{Key: "enter"})
	if dock.screen != nil {
		t.Fatal("expected ThemePickerScreen closed after Enter")
	}
	if dock.Theme() != previewed || changed != previewed {
		t.Fatalf("expected Enter to persist theme %q, got %q (callback %q)", previewed, dock.Theme(), changed)
	}

	// Verify banner includes model, effort, and usage tokens.
	idleFrame := dock.ComposeFrame(80)
	joined := StripANSI(strings.Join(idleFrame.Lines, "\n"))
	if !strings.Contains(joined, "gpt-test") || !strings.Contains(joined, "medium") {
		t.Fatalf("expected model and effort in banner:\n%s", joined)
	}
}

func TestDockSkillExecution(t *testing.T) {
	home := t.TempDir()
	cwd := t.TempDir()
	skillPath := filepath.Join(home, ".agents", "skills", "demo-skill", "SKILL.md")
	if err := os.MkdirAll(filepath.Dir(skillPath), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(skillPath, []byte("---\nname: demo-skill\ndescription: Demo skill\n---\nFollow demo steps.\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	var out, errBuf bytes.Buffer
	var gotInput string
	err := Run(context.Background(), AppConfig{
		Version: "0.1.0",
		Cwd:     cwd,
		HomeDir: home,
		RunTurn: func(ctx context.Context, input string, obs *core.TurnObserver) (string, error) {
			gotInput = input
			return "skill ok", nil
		},
		In:  strings.NewReader("/demo-skill check this\n/exit\n"),
		Out: &out,
		Err: &errBuf,
	})
	if err != nil {
		t.Fatalf("Run: %v", err)
	}
	if !strings.Contains(gotInput, "/demo-skill check this") ||
		!strings.Contains(gotInput, `<skill name="demo-skill"`) ||
		!strings.Contains(gotInput, "Follow demo steps.") {
		t.Fatalf("expected expanded skill prompt in RunTurn, got:\n%s", gotInput)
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

	// /continue and /sessions open session picker; /session delegates to HandleSlash.
	for _, cmd := range []string{"/continue", "/sessions"} {
		dock.dispatchSlashInteractive(context.Background(), cmd)
		if dock.modal == nil || dock.modalKind != modalSessions {
			t.Fatalf("expected %s to open sessions picker", cmd)
		}
		dock.handleEvent(context.Background(), KeyEvent{Key: "escape"})
	}
	dock.dispatchSlashInteractive(context.Background(), "/session")
	if dock.modal != nil && dock.modalKind == modalSessions {
		t.Fatal("expected /session to delegate to HandleSlash, not open sessions picker")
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

func TestProviderPickerScreen(t *testing.T) {
	opts := []ProviderOption{
		{ID: "openrouter", Label: "OpenRouter (API Key)", Configured: false, AuthLabel: "api key"},
		{ID: "opencode-go", Label: "OpenCode Go (API Key)", Configured: true, AuthLabel: "api key"},
		{ID: "openai", Label: "OpenAI (API Key)", Configured: false, AuthLabel: "api key"},
	}
	p := NewProviderPickerScreen(opts, "opencode-go")
	lines, _, _ := p.RenderWithCursor(80)
	plain := StripANSI(strings.Join(lines, "\n"))
	if !strings.Contains(plain, "Provider") {
		t.Fatalf("expected title 'Provider', got:\n%s", plain)
	}
	if !strings.Contains(plain, "> OpenCode Go (API Key)") || !strings.Contains(plain, "logged in • api key") {
		t.Fatalf("expected pre-selected configured opencode-go row, got:\n%s", plain)
	}
	if !strings.Contains(plain, "not configured • api key") {
		t.Fatalf("expected unconfigured status label, got:\n%s", plain)
	}
	if !strings.Contains(plain, "Keyboard: ↑/↓ Navigate  enter Select  esc Cancel") {
		t.Fatalf("expected footer hints, got:\n%s", plain)
	}

	p.HandleEvent(KeyEvent{Key: "down"})
	p.HandleEvent(KeyEvent{Key: "enter"})
	if !p.Done() || p.Cancelled() || p.Selected() == nil || p.Selected().ID != "openai" {
		t.Fatalf("expected openai selected, got done=%v cancelled=%v sel=%+v", p.Done(), p.Cancelled(), p.Selected())
	}

	p2 := NewProviderPickerScreen(opts, "")
	p2.HandleEvent(KeyEvent{Key: "escape"})
	if !p2.Done() || !p2.Cancelled() || p2.Selected() != nil {
		t.Fatalf("expected cancelled provider picker")
	}
}

func TestModelEffortPickerScreen(t *testing.T) {
	models := []string{
		"alpha-1", "alpha-2", "alpha-3", "alpha-4", "alpha-5",
		"beta-1", "beta-2", "beta-3", "beta-4", "beta-5",
		"gamma-1", "gamma-2", "gamma-3", "gamma-4", "gamma-5",
	}
	efforts := []string{"minimal", "low", "medium", "high", "xhigh", "max"}
	mp := NewModelEffortPickerScreen("Model (OpenCode Go (API Key))", models, efforts, "gamma-3", "medium", true)

	lines, _, _ := mp.RenderWithCursor(80)
	plain := StripANSI(strings.Join(lines, "\n"))
	if !strings.Contains(plain, "Model (OpenCode Go (API Key))") {
		t.Fatalf("expected title, got:\n%s", plain)
	}
	if !strings.Contains(plain, "↑ ") || !strings.Contains(plain, " more") {
		t.Fatalf("expected scroll indicator for >12 models, got:\n%s", plain)
	}
	if !strings.Contains(plain, "> gamma-3") {
		t.Fatalf("expected pre-selected gamma-3, got:\n%s", plain)
	}
	if !strings.Contains(plain, "Effort:") || !strings.Contains(plain, " medium ") || !strings.Contains(plain, " max ") {
		t.Fatalf("expected effort pill bar, got:\n%s", plain)
	}
	if !strings.Contains(plain, "Keyboard: ↑/↓ Model  ←/→ Effort  enter Select  esc Cancel") {
		t.Fatalf("expected footer hints, got:\n%s", plain)
	}

	// ←/→ cycles effort when search is empty.
	mp.HandleEvent(KeyEvent{Key: "right"})
	mp.HandleEvent(KeyEvent{Key: "right"})
	// Tab cycles forward, Shift+Tab backward.
	mp.HandleEvent(KeyEvent{Key: "tab"})
	mp.HandleEvent(KeyEvent{Key: "shift+tab"})
	mp.HandleEvent(KeyEvent{Key: "enter"})
	if !mp.Done() || mp.Cancelled() || mp.SelectedModel() != "gamma-3" || mp.SelectedEffort() != "xhigh" {
		t.Fatalf("expected gamma-3 / xhigh, got model=%q effort=%q cancelled=%v", mp.SelectedModel(), mp.SelectedEffort(), mp.Cancelled())
	}

	// Live search filtering & custom model entry.
	mp2 := NewModelEffortPickerScreen("Model (Custom)", models, efforts, "", "low", true)
	for _, r := range "my-custom" {
		mp2.HandleEvent(KeyEvent{Key: string(r), Rune: r})
	}
	// ←/→ must NOT cycle effort while search is non-empty.
	mp2.HandleEvent(KeyEvent{Key: "right"})
	cLines, _, _ := mp2.RenderWithCursor(80)
	cPlain := StripANSI(strings.Join(cLines, "\n"))
	if !strings.Contains(cPlain, "Use custom model: my-custom") {
		t.Fatalf("expected custom model prompt, got:\n%s", cPlain)
	}
	// Tab still cycles effort even when search is non-empty.
	mp2.HandleEvent(KeyEvent{Key: "tab"})
	mp2.HandleEvent(KeyEvent{Key: "enter"})
	if mp2.SelectedModel() != "my-custom" || mp2.SelectedEffort() != "medium" {
		t.Fatalf("expected my-custom / medium, got model=%q effort=%q", mp2.SelectedModel(), mp2.SelectedEffort())
	}

	// Backspace edits filter back to matching models.
	mp3 := NewModelEffortPickerScreen("Model (Test)", models, efforts, "", "low", false)
	for _, r := range "zzz" {
		mp3.HandleEvent(KeyEvent{Key: string(r), Rune: r})
	}
	noMatch, _, _ := mp3.RenderWithCursor(80)
	if !strings.Contains(StripANSI(strings.Join(noMatch, "\n")), "No matching models.") {
		t.Fatalf("expected 'No matching models.' when allowCustom=false")
	}
	for i := 0; i < 3; i++ {
		mp3.HandleEvent(KeyEvent{Key: "backspace"})
	}
	mp3.HandleEvent(KeyEvent{Key: "enter"})
	if mp3.SelectedModel() != "alpha-1" {
		t.Fatalf("expected alpha-1 after clearing filter, got %q", mp3.SelectedModel())
	}
}

func TestDockTwoStepModelPickerAndSettingsFlow(t *testing.T) {
	var out bytes.Buffer
	var (
		gotProvider   string
		gotModel      string
		gotEffort     string
		gotSaveDef    bool
		discoverCalls atomic.Int32
		selectCalls   int
		curProvider   = "opencode-go"
		curModel      = "glm-5.3"
		curEffort     = "medium"
	)

	dock := NewNativeDock(AppConfig{
		Cwd:         t.TempDir(),
		Theme:       "quartz-ansi",
		ModelLabel:  func() string { return curModel },
		EffortLabel: func() string { return curEffort },
		LoadSettings: func() SettingsValues {
			v := DefaultSettingsValues()
			v.DefaultProvider = curProvider
			v.DefaultModel = curModel
			v.DefaultEffort = curEffort
			return v
		},
		Providers: func() []ProviderOption {
			return []ProviderOption{
				{ID: "openrouter", Label: "OpenRouter (API Key)", Configured: false, AuthLabel: "api key"},
				{ID: "opencode-go", Label: "OpenCode Go (API Key)", Configured: true, AuthLabel: "api key"},
			}
		},
		DiscoverModels: func(ctx context.Context, providerID string) ([]string, []string, error) {
			discoverCalls.Add(1)
			return []string{"glm-5.3", "kimi-k2.5"}, []string{"minimal", "low", "medium", "high", "xhigh", "max"}, nil
		},
		OnModelEffortSelect: func(providerID, modelID, effort string, saveAsDefault bool) error {
			selectCalls++
			gotProvider, gotModel, gotEffort, gotSaveDef = providerID, modelID, effort, saveAsDefault
			curProvider, curModel, curEffort = providerID, modelID, effort
			return nil
		},
		In:  strings.NewReader(""),
		Out: &out,
	})

	drainUI := func() {
		select {
		case fn := <-dock.uiCh:
			fn()
		case <-time.After(2 * time.Second):
			t.Fatal("timed out waiting for async DiscoverModels UI callback")
		}
	}

	// 1) /model opens ProviderPickerScreen -> ModelEffortPickerScreen -> OnModelEffortSelect(saveAsDefault=false).
	dock.dispatchSlashInteractive(context.Background(), "/model")
	if _, ok := dock.screen.(*ProviderPickerScreen); !ok {
		t.Fatalf("expected ProviderPickerScreen, got %T", dock.screen)
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "enter"})
	drainUI()
	if got := discoverCalls.Load(); got != 1 {
		t.Fatalf("expected 1 DiscoverModels call, got %d", got)
	}
	if _, ok := dock.screen.(*ModelEffortPickerScreen); !ok {
		t.Fatalf("expected ModelEffortPickerScreen, got %T", dock.screen)
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "down"})  // kimi-k2.5
	dock.handleEvent(context.Background(), KeyEvent{Key: "right"}) // high
	dock.handleEvent(context.Background(), KeyEvent{Key: "enter"})
	if dock.screen != nil {
		t.Fatalf("expected screen closed after /model selection, got %T", dock.screen)
	}
	if selectCalls != 1 || gotProvider != "opencode-go" || gotModel != "kimi-k2.5" || gotEffort != "high" || gotSaveDef {
		t.Fatalf("unexpected /model select: calls=%d prov=%q model=%q effort=%q save=%v", selectCalls, gotProvider, gotModel, gotEffort, gotSaveDef)
	}

	// 2) /settings -> Default Model opens 2-step picker with saveAsDefault=true and reopens SettingsScreen.
	dock.dispatchSlashInteractive(context.Background(), "/settings")
	if _, ok := dock.screen.(*SettingsScreen); !ok {
		t.Fatalf("expected SettingsScreen, got %T", dock.screen)
	}
	for i := 0; i < 6; i++ {
		dock.handleEvent(context.Background(), KeyEvent{Key: "down"})
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "enter"})
	if _, ok := dock.screen.(*ProviderPickerScreen); !ok {
		t.Fatalf("expected ProviderPickerScreen from /settings Default Model, got %T", dock.screen)
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "enter"})
	drainUI()
	if _, ok := dock.screen.(*ModelEffortPickerScreen); !ok {
		t.Fatalf("expected ModelEffortPickerScreen from /settings, got %T", dock.screen)
	}
	dock.handleEvent(context.Background(), KeyEvent{Key: "right"}) // xhigh
	dock.handleEvent(context.Background(), KeyEvent{Key: "enter"})
	if selectCalls != 2 || gotProvider != "opencode-go" || gotModel != "kimi-k2.5" || gotEffort != "xhigh" || !gotSaveDef {
		t.Fatalf("unexpected /settings select: calls=%d prov=%q model=%q effort=%q save=%v", selectCalls, gotProvider, gotModel, gotEffort, gotSaveDef)
	}
	if _, ok := dock.screen.(*SettingsScreen); !ok {
		t.Fatalf("expected SettingsScreen reopened after /settings Default Model, got %T", dock.screen)
	}
}
