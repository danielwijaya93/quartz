package cli

import (
	"bytes"
	"path/filepath"
	"strings"
	"testing"

	"github.com/danielwijaya93/quartz/internal/auth"
	"github.com/danielwijaya93/quartz/internal/core"
)

func TestHandleSlashUnknownReturnsFalse(t *testing.T) {
	handled, out, exit := HandleSlashCommand("/nonexistent-skill arg1", &SlashContext{})
	if handled || out != "" || exit {
		t.Fatalf("expected unknown slash to return (false, \"\", false), got (%v, %q, %v)", handled, out, exit)
	}
}

func TestHandleModelOpenRouterAndKnownProvider(t *testing.T) {
	sctx := &SlashContext{Provider: "openrouter", Model: "google/gemini-2.5-flash"}
	_, out, _ := HandleSlashCommand("/model anthropic/claude-sonnet-4", sctx)
	if sctx.Provider != "openrouter" || sctx.Model != "anthropic/claude-sonnet-4" {
		t.Fatalf("expected OpenRouter model ID preserved, got provider=%q model=%q (out=%q)",
			sctx.Provider, sctx.Model, out)
	}

	_, out, _ = HandleSlashCommand("/model openai/gpt-4.1", sctx)
	if sctx.Provider != "openai" || sctx.Model != "gpt-4.1" {
		t.Fatalf("expected known provider prefix split, got provider=%q model=%q (out=%q)",
			sctx.Provider, sctx.Model, out)
	}
}

func TestHandleSettingsModelOpenRouter(t *testing.T) {
	tmp := t.TempDir()
	cfg := filepath.Join(tmp, "config.json")
	sctx := &SlashContext{SettingsPath: cfg}
	HandleSlashCommand("/settings set provider openrouter", sctx)
	HandleSlashCommand("/settings set model anthropic/claude-sonnet-4", sctx)

	settings, err := auth.LoadSettings(cfg)
	if err != nil {
		t.Fatalf("LoadSettings failed: %v", err)
	}
	if settings.DefaultProvider != "openrouter" {
		t.Fatalf("expected provider=openrouter, got %q", settings.DefaultProvider)
	}
	if settings.DefaultModel != "anthropic/claude-sonnet-4" {
		t.Fatalf("expected model=anthropic/claude-sonnet-4, got %q", settings.DefaultModel)
	}
}

func TestSessionsLogoutAliasRemovedAndConfigUsage(t *testing.T) {
	var stdout, stderr bytes.Buffer
	code := runSessionsCmd([]string{"logout", "abc"}, &stdout, &stderr, t.TempDir())
	if code != 2 {
		t.Fatalf("expected exit 2 for removed sessions logout alias, got %d (stderr=%q)", code, stderr.String())
	}
	stderr.Reset()
	code = runConfigCmd(nil, &stdout, &stderr, filepath.Join(t.TempDir(), "config.json"))
	if code != 2 || !strings.Contains(stderr.String(), "get") {
		t.Fatalf("expected config usage to include get, got code=%d stderr=%q", code, stderr.String())
	}
}

func TestHeadlessPassesSystemPromptAndScratchDir(t *testing.T) {
	tmp := t.TempDir()
	llm := &mockLLM{resp: core.CompletionResponse{Text: "ok"}}
	var stdout, stderr bytes.Buffer
	code := runHeadlessWith(
		[]string{"-p", "hello", "--no-meter"},
		&stdout,
		&stderr,
		nil,
		headlessDeps{
			provider:     llm,
			sessionsDir:  filepath.Join(tmp, "sessions"),
			settingsPath: filepath.Join(tmp, "config.json"),
			homeDir:      tmp,
		},
	)
	if code != 0 {
		t.Fatalf("expected exit 0, got %d (stderr=%s)", code, stderr.String())
	}
	if len(llm.lastReq.Messages) < 2 || llm.lastReq.Messages[0].Role != core.RoleSystem {
		t.Fatalf("expected system message as msgs[0], got %+v", llm.lastReq.Messages)
	}
	sys := llm.lastReq.Messages[0].TextContent()
	if !strings.Contains(sys, filepath.Join(tmp, ".quartz", "scratch")) {
		t.Fatalf("expected per-session scratch dir in system prompt, got snippet=%q", sys[:min(len(sys), 300)])
	}
}
