package cli

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestMCPCLIFullLifecycle(t *testing.T) {
	dir := t.TempDir()
	cfgPath := filepath.Join(dir, "mcp.json")
	t.Setenv("QUARTZ_MCP_CONFIG", cfgPath)
	t.Setenv("QUARTZ_MCP_AUTH", filepath.Join(dir, "mcp_auth.json"))

	run := func(args ...string) (int, string, string) {
		var out, errBuf bytes.Buffer
		code := RunSubcommand("mcp", args, &out, &errBuf)
		return code, out.String(), errBuf.String()
	}

	// Empty list
	code, out, _ := run("list")
	if code != 0 || !strings.Contains(out, "No MCP servers configured") {
		t.Fatalf("empty list: code=%d out=%q", code, out)
	}

	// Add HTTP server with header and --disabled
	code, out, errOut := run("add", "exa", "--url", "https://mcp.exa.ai/mcp", "--header", "x-api-key=secret123", "--disabled")
	if code != 0 || !strings.Contains(out, "Saved MCP server 'exa'") {
		t.Fatalf("add http: code=%d out=%q err=%q", code, out, errOut)
	}

	// Add stdio server with --env, --cwd, and -- args
	code, out, errOut = run("add", "local-tool", "--env", "FOO=bar", "--cwd", "/tmp", "--", "python3", "-m", "demo", "--flag")
	if code != 0 || !strings.Contains(out, "Saved MCP server 'local-tool'") {
		t.Fatalf("add stdio: code=%d out=%q err=%q", code, out, errOut)
	}

	// List shows both with status
	code, out, _ = run("list")
	if code != 0 || !strings.Contains(out, "exa [disabled]") || !strings.Contains(out, "local-tool [enabled]") {
		t.Fatalf("list: code=%d out=%q", code, out)
	}

	// Show redacts secrets by default, --raw reveals
	code, out, _ = run("show", "exa")
	if code != 0 || strings.Contains(out, "secret123") || !strings.Contains(out, "<redacted>") {
		t.Fatalf("show redacted: code=%d out=%q", code, out)
	}
	code, out, _ = run("show", "exa", "--raw")
	if code != 0 || !strings.Contains(out, "secret123") {
		t.Fatalf("show raw: code=%d out=%q", code, out)
	}

	// Enable / disable / --all
	code, out, _ = run("enable", "exa")
	if code != 0 || !strings.Contains(out, "Enabled MCP server(s): exa") {
		t.Fatalf("enable: code=%d out=%q", code, out)
	}
	code, out, _ = run("disable", "--all")
	if code != 0 || !strings.Contains(out, "Disabled MCP server(s): exa, local-tool") {
		t.Fatalf("disable --all: code=%d out=%q", code, out)
	}

	// Remove
	code, out, _ = run("remove", "local-tool")
	if code != 0 || !strings.Contains(out, "Removed MCP server 'local-tool'") {
		t.Fatalf("remove: code=%d out=%q", code, out)
	}
	code, _, _ = run("remove", "nonexistent")
	if code != 1 {
		t.Fatalf("remove nonexistent expected 1, got %d", code)
	}

	// Logout
	authPath := filepath.Join(dir, "mcp_auth.json")
	_ = os.WriteFile(authPath, []byte(`{"exa":{"access_token":"tok"}}`), 0o600)
	code, out, _ = run("logout", "exa")
	if code != 0 || !strings.Contains(out, "Logged out of MCP server 'exa'") {
		t.Fatalf("logout: code=%d out=%q", code, out)
	}
	rawAuth, _ := os.ReadFile(authPath)
	if strings.Contains(string(rawAuth), "tok") {
		t.Fatalf("token not removed: %s", string(rawAuth))
	}
}

func TestAuthAndConfigParityAliases(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("QUARTZ_CONFIG_FILE", filepath.Join(dir, "config.json"))

	var out, errBuf bytes.Buffer
	if code := runConfigCmd([]string{"set", "effort", "xhigh"}, &out, &errBuf, filepath.Join(dir, "config.json")); code != 0 {
		t.Fatalf("config set effort xhigh failed: code=%d err=%q", code, errBuf.String())
	}
	out.Reset()
	if code := runConfigCmd([]string{"get", "effort"}, &out, &errBuf, filepath.Join(dir, "config.json")); code != 0 || strings.TrimSpace(out.String()) != "xhigh" {
		t.Fatalf("config get effort failed: code=%d out=%q", code, out.String())
	}

	authPath := filepath.Join(dir, "auth.json")
	out.Reset()
	if code := runAuthCmd([]string{"login", "openai", "sk-test"}, &out, &errBuf, authPath); code != 0 {
		t.Fatalf("auth login failed: code=%d err=%q", code, errBuf.String())
	}
	out.Reset()
	if code := runAuthCmd([]string{"status"}, &out, &errBuf, authPath); code != 0 || !strings.Contains(out.String(), "openai") {
		t.Fatalf("auth status failed: code=%d out=%q", code, out.String())
	}
	out.Reset()
	if code := runAuthCmd([]string{"logout", "openai"}, &out, &errBuf, authPath); code != 0 {
		t.Fatalf("auth logout failed: code=%d err=%q", code, errBuf.String())
	}
}

func TestACPDoctorMissingBinaryJSON(t *testing.T) {
	dir := t.TempDir()
	acpCfg := filepath.Join(dir, "acp.json")
	_ = os.WriteFile(acpCfg, []byte(`{"command":"nonexistent-acp-bin-xyz-999"}`), 0o600)
	t.Setenv("ACP_CONFIG", acpCfg)

	var out, errBuf bytes.Buffer
	code := RunSubcommand("acp", []string{"doctor", "--cwd", dir, "--json"}, &out, &errBuf)
	if code != 1 {
		t.Fatalf("expected exit 1 for missing acp binary, got %d (out=%q err=%q)", code, out.String(), errBuf.String())
	}
	var report map[string]any
	if err := json.Unmarshal(out.Bytes(), &report); err != nil {
		t.Fatalf("invalid json output: %v (%q)", err, out.String())
	}
	if found, _ := report["found"].(bool); found {
		t.Fatalf("expected found=false, got %+v", report)
	}
}

func TestHeadlessFlagsParity(t *testing.T) {
	var errBuf bytes.Buffer
	f, err := parseHeadlessFlags([]string{
		"-p", "hello",
		"-r", "my-session",
		"-c",
		"--fork",
		"--image", "a.png",
		"--attach", "b.jpg",
		"--verbose",
		"--no-meter",
		"--progress-every", "3",
		"--effort", "xhigh",
	}, &errBuf)
	if err != nil {
		t.Fatalf("parseHeadlessFlags failed: %v (stderr=%q)", err, errBuf.String())
	}
	if f.prompt != "hello" || f.resume != "my-session" || !f.cont || !f.fork || !f.verbose || !f.noMeter || f.progressEvery != 3 || f.effort != "xhigh" {
		t.Fatalf("unexpected parsed flags: %+v", f)
	}
	if len(f.images) != 2 || f.images[0] != "a.png" || f.images[1] != "b.jpg" {
		t.Fatalf("unexpected images: %+v", f.images)
	}
}

func TestDocsCLISubcommand(t *testing.T) {
	var out, errBuf bytes.Buffer
	if code := RunSubcommand("docs", []string{"list"}, &out, &errBuf); code != 0 || !strings.Contains(out.String(), "CHANNEL_MAINTENANCE") {
		t.Fatalf("docs list failed: code=%d out=%q err=%q", code, out.String(), errBuf.String())
	}
	out.Reset()
	if code := RunSubcommand("docs", []string{"readme"}, &out, &errBuf); code != 0 || !strings.Contains(out.String(), "quartz sudo restart") {
		t.Fatalf("docs readme failed: code=%d err=%q", code, errBuf.String())
	}
	out.Reset()
	if code := RunSubcommand("docs", []string{"search", "sudo restart"}, &out, &errBuf); code != 0 || !strings.Contains(out.String(), "README:") {
		t.Fatalf("docs search failed: code=%d out=%q err=%q", code, out.String(), errBuf.String())
	}
}
