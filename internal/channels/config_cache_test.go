package channels

import (
	"os"
	"path/filepath"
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
