package channels

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func writeConfigAt(t *testing.T, path, content string, modTime time.Time) {
	t.Helper()
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatalf("write config: %v", err)
	}
	if err := os.Chtimes(path, modTime, modTime); err != nil {
		t.Fatalf("chtimes config: %v", err)
	}
}

func TestBoolConfigCacheDefaultsAndCoercion(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "config.json")
	base := time.Now().Add(-time.Hour)
	cache := newBoolConfigCache(path)

	if cache.Bool("no_reply_enabled", false) {
		t.Fatal("missing file: expected default false")
	}
	if !cache.Bool("no_reply_enabled", true) {
		t.Fatal("missing file: expected caller default true")
	}

	writeConfigAt(t, path, `{"no_reply_enabled": true}`, base)
	if !cache.Bool("no_reply_enabled", false) {
		t.Fatal("bool true: expected true")
	}

	writeConfigAt(t, path, `{"no_reply_enabled": "off"}`, base.Add(time.Second))
	if cache.Bool("no_reply_enabled", true) {
		t.Fatal("string off: expected false")
	}

	writeConfigAt(t, path, `{"other": 1}`, base.Add(2*time.Second))
	if !cache.Bool("no_reply_enabled", true) {
		t.Fatal("missing key: expected caller default true")
	}
}

func TestBoolConfigCacheHotReloadAndLastGood(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "config.json")
	base := time.Now().Add(-time.Hour)
	cache := newBoolConfigCache(path)

	writeConfigAt(t, path, `{"no_reply_enabled": true}`, base)
	if !cache.Bool("no_reply_enabled", false) {
		t.Fatal("initial true: expected true")
	}

	writeConfigAt(t, path, `{"no_reply_enabled": false}`, base.Add(time.Second))
	if cache.Bool("no_reply_enabled", true) {
		t.Fatal("hot flip: expected false without recreating the cache")
	}

	writeConfigAt(t, path, `{not json`, base.Add(2*time.Second))
	if cache.Bool("no_reply_enabled", true) {
		t.Fatal("corrupt file: expected last-good false")
	}

	writeConfigAt(t, path, `{"no_reply_enabled": true}`, base.Add(3*time.Second))
	if !cache.Bool("no_reply_enabled", false) {
		t.Fatal("recovered true: expected true")
	}
}

func TestFormatBackgroundWakePromptToggle(t *testing.T) {
	enabled := FormatBackgroundWakePrompt("notice", true)
	if !strings.Contains(enabled, "reply with exactly NO_REPLY") {
		t.Fatalf("enabled prompt missing NO_REPLY instruction: %q", enabled)
	}
	disabled := FormatBackgroundWakePrompt("notice", false)
	if strings.Contains(disabled, "NO_REPLY") {
		t.Fatalf("disabled prompt must not mention NO_REPLY: %q", disabled)
	}
	if !strings.Contains(disabled, "report the result to the user") {
		t.Fatalf("disabled prompt missing report instruction: %q", disabled)
	}
}

func TestGatewayNoReplyToggleOffSendsAndHotFlipSuppresses(t *testing.T) {
	dir := t.TempDir()
	cfgPath := filepath.Join(dir, "config.json")
	base := time.Now().Add(-time.Hour)
	writeConfigAt(t, cfgPath, `{"no_reply_enabled": false}`, base)
	cache := newBoolConfigCache(cfgPath)

	handler := func(_ context.Context, req TurnRequest) (TurnResponse, error) {
		return TurnResponse{SessionID: req.SessionID, Text: "NO_REPLY"}, nil
	}
	gw, store, mt := wakeTestGateway(t, dir, handler)
	defer store.Close()
	gw.cfg.NoReplyEnabled = false
	gw.cfg.NoReplyLoader = func() bool { return cache.Bool("no_reply_enabled", false) }

	if _, err := store.UpsertThread("email", "T-wake", "sess-wake", "Deploy", "M-last", "alice@example.com", "idle"); err != nil {
		t.Fatalf("UpsertThread: %v", err)
	}

	gw.HandleBackgroundWake("sess-wake", "first")
	gw.Wait()
	mt.mu.Lock()
	sent := len(mt.sentReplies)
	var firstText string
	if sent == 1 {
		firstText = mt.sentReplies[0].Text
	}
	mt.mu.Unlock()
	if sent != 1 || firstText != "NO_REPLY" {
		t.Fatalf("toggle off: expected 1 literal NO_REPLY email, got sent=%d text=%q", sent, firstText)
	}

	writeConfigAt(t, cfgPath, `{"no_reply_enabled": true}`, base.Add(time.Second))
	gw.HandleBackgroundWake("sess-wake", "second")
	gw.Wait()
	mt.mu.Lock()
	sent = len(mt.sentReplies)
	mt.mu.Unlock()
	if sent != 1 {
		t.Fatalf("toggle hot-flipped on: expected still 1 email, got %d", sent)
	}
}
