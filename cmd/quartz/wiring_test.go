package main

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/danielwijaya93/quartz/internal/acp"
	"github.com/danielwijaya93/quartz/internal/channels"
)

func TestBuildChannelDeps(t *testing.T) {
	deps := buildChannelDeps()
	if deps.BuildHandler == nil {
		t.Fatal("expected BuildHandler to be non-nil")
	}
	if deps.BuildACPHandler == nil {
		t.Fatal("expected BuildACPHandler to be non-nil")
	}

	// Non-ACP BuildHandler drives core Python `quartz acp-serve` over ACP.
	h, err := deps.BuildHandler(channels.GatewayConfig{
		Cwd:      t.TempDir(),
		Provider: "openai",
		Model:    "gpt-5",
		Effort:   "high",
	})
	if err != nil || h == nil {
		t.Fatalf("expected valid BuildHandler, got handler=%v err=%v", h, err)
	}
	argv := resolveQuartzServeArgv(channels.GatewayConfig{
		Cwd:      "/tmp/work",
		Provider: "openai",
		Model:    "gpt-5",
		Effort:   "medium",
	})
	joined := strings.Join(argv, " ")
	for _, want := range []string{"acp-serve", "--cwd /tmp/work", "--provider openai", "--model gpt-5", "--effort medium"} {
		if !strings.Contains(joined, want) {
			t.Fatalf("resolveQuartzServeArgv() = %q, want substring %q", joined, want)
		}
	}

	// BuildACPHandler with empty Cwd falls back to os.Getwd() and succeeds.
	acpDefault, err := deps.BuildACPHandler(channels.GatewayConfig{})
	if err != nil || acpDefault == nil {
		t.Fatalf("BuildACPHandler default failed: handler=%v err=%v", acpDefault, err)
	}

	// BuildACPHandler with a dummy failing executable exercises prompt/image block assembly.
	dir := t.TempDir()
	fakeAgent := filepath.Join(dir, "fake-acp.sh")
	if err := os.WriteFile(fakeAgent, []byte("#!/bin/sh\nexit 1\n"), 0o755); err != nil {
		t.Fatalf("write fake agent: %v", err)
	}
	acpHandler, err := deps.BuildACPHandler(channels.GatewayConfig{
		Cwd:      dir,
		ACPAgent: fakeAgent + " --flag",
	})
	if err != nil || acpHandler == nil {
		t.Fatalf("BuildACPHandler custom failed: handler=%v err=%v", acpHandler, err)
	}

	_, err = acpHandler(context.Background(), channels.TurnRequest{
		SessionID: "sess-1",
		Prompt:    "hello",
		Images: []channels.InboundImage{
			{MimeType: "", DataBase64: "AAAA"},
			{MimeType: "image/jpeg", DataBase64: ""},
		},
	})
	if err == nil {
		t.Fatal("expected error from failing fake ACP agent")
	}

	// Also exercise empty prompt + no valid images fallback block.
	_, err = acpHandler(context.Background(), channels.TurnRequest{
		SessionID: "sess-2",
		Prompt:    "   ",
	})
	if err == nil {
		t.Fatal("expected error from failing fake ACP agent on empty prompt")
	}
}

func TestOutboundAttachmentsMapping(t *testing.T) {
	if got := outboundAttachments(nil); got != nil {
		t.Fatalf("outboundAttachments(nil) = %v, want nil", got)
	}
	got := outboundAttachments([]acp.TurnAttachment{
		{Path: "/tmp/shot.png", Filename: "shot.png", ContentType: "image/png"},
		{Path: "", Filename: "ignored.png"},
		{Path: "/tmp/report.pdf", Filename: "report.pdf"},
	})
	if len(got) != 2 {
		t.Fatalf("outboundAttachments() = %v, want 2 entries (empty path skipped)", got)
	}
	if got[0].Path != "/tmp/shot.png" || got[0].Filename != "shot.png" || got[0].ContentType != "image/png" {
		t.Fatalf("got[0] = %+v, want shot.png image/png", got[0])
	}
	if got[1].Path != "/tmp/report.pdf" || got[1].Filename != "report.pdf" {
		t.Fatalf("got[1] = %+v, want report.pdf", got[1])
	}
}

func TestMainCLIHelper(t *testing.T) {
	if os.Getenv("GO_WANT_MAIN_HELPER") != "1" {
		return
	}
	for i, arg := range os.Args {
		if arg == "--" {
			os.Args = append([]string{"quartz-go"}, os.Args[i+1:]...)
			break
		}
	}
	main()
	os.Exit(0)
}

func TestMainCLIDispatch(t *testing.T) {
	run := func(cliArgs ...string) (string, int) {
		t.Helper()
		cmdArgs := append([]string{"-test.run=^TestMainCLIHelper$", "--"}, cliArgs...)
		cmd := exec.Command(os.Args[0], cmdArgs...)
		cmd.Env = append(os.Environ(), "GO_WANT_MAIN_HELPER=1")
		out, err := cmd.CombinedOutput()
		code := 0
		if err != nil {
			if exitErr, ok := err.(*exec.ExitError); ok {
				code = exitErr.ExitCode()
			} else {
				t.Fatalf("exec failed unexpectedly: %v", err)
			}
		}
		return string(out), code
	}

	tests := []struct {
		name     string
		args     []string
		wantCode int
		wantSub  string
	}{
		{"version flag", []string{"--version"}, 0, version},
		{"short version", []string{"-v"}, 0, version},
		{"help flag", []string{"--help"}, 0, "Usage:"},
		{"short help", []string{"-h"}, 0, "quartz-go"},
		{"no args", nil, 2, "Usage:"},
		{"unknown subcommand", []string{"bogus-cmd"}, 2, "unknown command: bogus-cmd"},
		{"channel without subarg", []string{"channel"}, 2, "Usage:"},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			out, code := run(tc.args...)
			if code != tc.wantCode {
				t.Fatalf("args=%v: got exit code %d, want %d\noutput:\n%s", tc.args, code, tc.wantCode, out)
			}
			if !strings.Contains(out, tc.wantSub) {
				t.Fatalf("args=%v: output %q does not contain %q", tc.args, out, tc.wantSub)
			}
		})
	}
}
