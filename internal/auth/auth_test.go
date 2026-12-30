package auth

import (
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"testing"
)

func TestStoreRoundtripAndPermissions(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "auth.json")
	store := NewStore(path)

	if err := store.Set("openrouter", Credentials{APIKey: "sk-or-test-123"}); err != nil {
		t.Fatalf("Set openrouter: %v", err)
	}
	if err := store.Set("custom", Credentials{APIKey: "sk-custom", BaseURL: "https://example.com/v1"}); err != nil {
		t.Fatalf("Set custom: %v", err)
	}

	info, err := os.Stat(path)
	if err != nil {
		t.Fatalf("stat auth.json: %v", err)
	}
	if perm := info.Mode().Perm(); perm != 0o600 {
		t.Fatalf("expected permissions 0600, got %04o", perm)
	}

	got, ok, err := store.Get("openrouter")
	if err != nil || !ok {
		t.Fatalf("Get openrouter: ok=%v err=%v", ok, err)
	}
	if got.APIKey != "sk-or-test-123" || got.BaseURL != "" {
		t.Fatalf("unexpected openrouter creds: %+v", got)
	}

	custom, ok, err := store.Get("custom")
	if err != nil || !ok {
		t.Fatalf("Get custom: ok=%v err=%v", ok, err)
	}
	if custom.APIKey != "sk-custom" || custom.BaseURL != "https://example.com/v1" {
		t.Fatalf("unexpected custom creds: %+v", custom)
	}

	list, err := store.List()
	if err != nil {
		t.Fatalf("List: %v", err)
	}
	if len(list) != 2 || list["openrouter"] != "api_key" || list["custom"] != "api_key" {
		t.Fatalf("unexpected List: %+v", list)
	}

	deleted, err := store.Delete("openrouter")
	if err != nil || !deleted {
		t.Fatalf("Delete openrouter: deleted=%v err=%v", deleted, err)
	}
	deleted, err = store.Delete("openrouter")
	if err != nil || deleted {
		t.Fatalf("second Delete openrouter: deleted=%v err=%v", deleted, err)
	}
	if _, ok, _ := store.Get("openrouter"); ok {
		t.Fatal("openrouter should have been deleted")
	}
}

func TestStoreScrubsLegacyGoogle(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "auth.json")
	content := `{"google":{"api_key":"legacy"},"openai":{"api_key":"sk-live"}}`
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatalf("write seed: %v", err)
	}
	store := NewStore(path)
	all, err := store.LoadAll()
	if err != nil {
		t.Fatalf("LoadAll: %v", err)
	}
	if _, exists := all["google"]; exists {
		t.Fatal("expected legacy google key to be scrubbed")
	}
	if all["openai"].APIKey != "sk-live" {
		t.Fatalf("expected openai key preserved, got %+v", all["openai"])
	}
}

func TestStoreConcurrentAccess(t *testing.T) {
	dir := t.TempDir()
	store := NewStore(filepath.Join(dir, "auth.json"))

	var wg sync.WaitGroup
	for i := 0; i < 16; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			name := fmt.Sprintf("prov-%d", i)
			if err := store.Set(name, Credentials{APIKey: fmt.Sprintf("key-%d", i)}); err != nil {
				t.Errorf("Set %s: %v", name, err)
			}
			if _, ok, err := store.Get(name); err != nil || !ok {
				t.Errorf("Get %s: ok=%v err=%v", name, ok, err)
			}
		}(i)
	}
	wg.Wait()

	all, err := store.LoadAll()
	if err != nil {
		t.Fatalf("LoadAll: %v", err)
	}
	if len(all) != 16 {
		t.Fatalf("expected 16 providers, got %d", len(all))
	}
}

func TestStoreResolveAPIKeyPrecedence(t *testing.T) {
	dir := t.TempDir()
	store := NewStore(filepath.Join(dir, "auth.json"))

	t.Setenv("OPENROUTER_API_KEY", "sk-env-or")
	t.Setenv("OPENAI_API_KEY", "sk-env-oa")
	t.Setenv("ANTHROPIC_API_KEY", "sk-env-ant")

	// Env fallback when not in auth.json.
	key, _, src := store.ResolveAPIKey("openrouter")
	if key != "sk-env-or" || src != "env:OPENROUTER_API_KEY" {
		t.Fatalf("got (%q, %q), want (sk-env-or, env:OPENROUTER_API_KEY)", key, src)
	}
	key, _, src = store.ResolveAPIKey("openai")
	if key != "sk-env-oa" || src != "env:OPENAI_API_KEY" {
		t.Fatalf("got (%q, %q), want (sk-env-oa, env:OPENAI_API_KEY)", key, src)
	}
	key, _, src = store.ResolveAPIKey("anthropic")
	if key != "sk-env-ant" || src != "env:ANTHROPIC_API_KEY" {
		t.Fatalf("got (%q, %q), want (sk-env-ant, env:ANTHROPIC_API_KEY)", key, src)
	}

	// auth.json takes precedence over env.
	if err := store.Set("openrouter", Credentials{APIKey: "sk-file-or"}); err != nil {
		t.Fatalf("Set: %v", err)
	}
	key, _, src = store.ResolveAPIKey("openrouter")
	if key != "sk-file-or" || src != "auth.json" {
		t.Fatalf("got (%q, %q), want (sk-file-or, auth.json)", key, src)
	}
}

func TestLoadAndSaveSettings(t *testing.T) {
	dir := t.TempDir()

	// Missing file returns defaults.
	s, err := LoadSettings(filepath.Join(dir, "missing.json"))
	if err != nil {
		t.Fatalf("LoadSettings missing: %v", err)
	}
	if s.CompactReserveTokens != DefaultCompactReserveTokens || s.Theme != DefaultTheme {
		t.Fatalf("unexpected defaults: %+v", s)
	}

	// Legacy config.json format (provider/model/effort).
	legacyPath := filepath.Join(dir, "config.json")
	legacyJSON := `{"provider":"openrouter","model":"anthropic/claude-sonnet-4","effort":"high","compact_reserve_tokens":20000}`
	if err := os.WriteFile(legacyPath, []byte(legacyJSON), 0o600); err != nil {
		t.Fatalf("write legacy: %v", err)
	}
	s, err = LoadSettings(legacyPath)
	if err != nil {
		t.Fatalf("LoadSettings legacy: %v", err)
	}
	if s.DefaultProvider != "openrouter" || s.DefaultModel != "anthropic/claude-sonnet-4" || s.DefaultEffort != "high" {
		t.Fatalf("legacy fields not mapped: %+v", s)
	}
	if s.CompactReserveTokens != 20000 {
		t.Fatalf("expected CompactReserveTokens=20000, got %d", s.CompactReserveTokens)
	}

	// SaveSettings roundtrip with custom providers and 0600 perms.
	settingsPath := filepath.Join(dir, "settings.json")
	s.CustomProviders = map[string]CustomProvider{
		"local-vllm": {
			BaseURL:      "http://127.0.0.1:8000/v1",
			DefaultModel: "qwen3-coder",
		},
	}
	if err := SaveSettings(settingsPath, s); err != nil {
		t.Fatalf("SaveSettings: %v", err)
	}
	info, err := os.Stat(settingsPath)
	if err != nil {
		t.Fatalf("stat settings.json: %v", err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Fatalf("expected 0600, got %04o", info.Mode().Perm())
	}
	reloaded, err := LoadSettings(settingsPath)
	if err != nil {
		t.Fatalf("reload settings: %v", err)
	}
	if reloaded.CustomProviders["local-vllm"].BaseURL != "http://127.0.0.1:8000/v1" {
		t.Fatalf("custom provider lost: %+v", reloaded.CustomProviders)
	}
}

func TestCorruptAuthJSONFailsClosed(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "auth.json")
	corrupt := []byte("{not valid json")
	if err := os.WriteFile(path, corrupt, 0o600); err != nil {
		t.Fatalf("write corrupt auth.json: %v", err)
	}
	store := NewStore(path)
	if _, err := store.LoadAll(); err == nil {
		t.Fatalf("expected error from LoadAll on corrupt auth.json")
	}
	if err := store.Set("openai", Credentials{APIKey: "sk-test"}); err == nil {
		t.Fatalf("expected error from Set on corrupt auth.json")
	}
	after, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read auth.json after failed Set: %v", err)
	}
	if string(after) != string(corrupt) {
		t.Fatalf("corrupt auth.json was overwritten: got %q", string(after))
	}
}
