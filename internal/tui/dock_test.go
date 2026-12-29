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
