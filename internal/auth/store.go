package auth

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
)

// legacyProviderKeys are removed providers whose entries are scrubbed on read.
var legacyProviderKeys = map[string]struct{}{
	"google": {},
}

// Credentials holds stored API-key credentials for a provider.
type Credentials struct {
	APIKey  string `json:"api_key"`
	BaseURL string `json:"base_url,omitempty"`
}

// Store is a thread-safe, atomic credential store backed by ~/.quartz/auth.json.
type Store struct {
	mu   sync.RWMutex
	path string
}

// DefaultAuthPath returns the resolved path to Quartz's auth.json file,
// honouring QUARTZ_AUTH_FILE when set.
func DefaultAuthPath() string {
	if override := strings.TrimSpace(os.Getenv("QUARTZ_AUTH_FILE")); override != "" {
		return expandPath(override)
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return filepath.Join(".quartz", "auth.json")
	}
	return filepath.Join(home, ".quartz", "auth.json")
}

// NewStore creates a Store backed by path (or DefaultAuthPath when empty).
func NewStore(path string) *Store {
	if strings.TrimSpace(path) == "" {
		path = DefaultAuthPath()
	}
	return &Store{path: expandPath(path)}
}

// Path returns the resolved path to the backing auth.json file.
func (s *Store) Path() string {
	return s.path
}

// LoadAll reads and parses all valid credentials from auth.json.
// Missing files return an empty map and a nil error.
func (s *Store) LoadAll() (map[string]Credentials, error) {
	s.mu.RLock()
	raw, scrubbed, err := s.readRawLocked()
	s.mu.RUnlock()
	if err != nil {
		return nil, err
	}
	if scrubbed {
		s.mu.Lock()
		fresh, stillScrubbed, rereadErr := s.readRawLocked()
		if rereadErr != nil {
			s.mu.Unlock()
			return nil, rereadErr
		}
		if stillScrubbed {
			_ = s.writeRawLocked(fresh)
		}
		raw = fresh
		s.mu.Unlock()
	}
	out := make(map[string]Credentials, len(raw))
	for name, val := range raw {
		creds, ok := parseCredentials(val)
		if ok {
			out[name] = creds
		}
	}
	return out, nil
}

// Get loads stored credentials for a single provider.
func (s *Store) Get(provider string) (Credentials, bool, error) {
	all, err := s.LoadAll()
	if err != nil {
		return Credentials{}, false, err
	}
	creds, ok := all[provider]
	return creds, ok, nil
}

// Set atomically stores credentials for provider with 0600 permissions.
func (s *Store) Set(provider string, creds Credentials) error {
	provider = strings.TrimSpace(provider)
	if provider == "" {
		return errors.New("auth: provider name must not be empty")
	}
	apiKey := strings.TrimSpace(creds.APIKey)
	if apiKey == "" {
		return errors.New("auth: api_key must not be empty")
	}
	entry := map[string]any{
		"api_key": apiKey,
	}
	if baseURL := strings.TrimSpace(creds.BaseURL); baseURL != "" {
		entry["base_url"] = baseURL
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	raw, _, err := s.readRawLocked()
	if err != nil {
		return err
	}
	raw[provider] = entry
	return s.writeRawLocked(raw)
}

// Delete removes stored credentials for provider from auth.json.
// Returns true if an entry existed and was removed.
func (s *Store) Delete(provider string) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	raw, _, err := s.readRawLocked()
	if err != nil {
		return false, err
	}
	if _, exists := raw[provider]; !exists {
		return false, nil
	}
	delete(raw, provider)
	if err := s.writeRawLocked(raw); err != nil {
		return false, err
	}
	return true, nil
}

// List returns {provider: "api_key"} for all providers with valid stored credentials.
func (s *Store) List() (map[string]string, error) {
	all, err := s.LoadAll()
	if err != nil {
		return nil, err
	}
	out := make(map[string]string, len(all))
	for name := range all {
		out[name] = "api_key"
	}
	return out, nil
}

// ProviderEnvVars returns candidate API-key environment variable names for provider.
func ProviderEnvVars(provider string) []string {
	switch strings.ToLower(strings.TrimSpace(provider)) {
	case "openrouter":
		return []string{"OPENROUTER_API_KEY"}
	case "openai":
		return []string{"OPENAI_API_KEY"}
	case "anthropic":
		return []string{"ANTHROPIC_API_KEY"}
	case "deepseek":
		return []string{"DEEPSEEK_API_KEY"}
	case "opencode-go", "opencode_go":
		return []string{"OPENCODE_GO_API_KEY", "OPENCODE_API_KEY"}
	default:
		norm := strings.ToUpper(strings.ReplaceAll(strings.TrimSpace(provider), "-", "_"))
		if norm == "" {
			return nil
		}
		return []string{norm + "_API_KEY"}
	}
}

// ResolveAPIKey resolves (apiKey, baseURL, source) for a provider.
// Precedence: auth.json > environment variable fallback.
// source is "auth.json", "env:<VAR>", or "none".
func (s *Store) ResolveAPIKey(provider string) (apiKey, baseURL, source string) {
	if s != nil {
		if creds, ok, err := s.Get(provider); err == nil && ok {
			return creds.APIKey, creds.BaseURL, "auth.json"
		}
	}
	for _, envName := range ProviderEnvVars(provider) {
		if val := strings.TrimSpace(os.Getenv(envName)); val != "" {
			norm := strings.ToUpper(strings.ReplaceAll(strings.TrimSpace(provider), "-", "_"))
			baseEnv := strings.TrimSpace(os.Getenv(norm + "_BASE_URL"))
			return val, baseEnv, "env:" + envName
		}
	}
	return "", "", "none"
}

func (s *Store) readRawLocked() (map[string]any, bool, error) {
	data, err := os.ReadFile(s.path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return map[string]any{}, false, nil
		}
		return nil, false, fmt.Errorf("auth: read %s: %w", s.path, err)
	}
	if len(bytes.TrimSpace(data)) == 0 {
		return map[string]any{}, false, nil
	}
	var raw map[string]any
	if err := json.Unmarshal(data, &raw); err != nil {
		return nil, false, fmt.Errorf("auth: parse %s: %w", s.path, err)
	}
	if raw == nil {
		return map[string]any{}, false, nil
	}
	scrubbed := false
	for key := range legacyProviderKeys {
		if _, ok := raw[key]; ok {
			delete(raw, key)
			scrubbed = true
		}
	}
	return raw, scrubbed, nil
}

func (s *Store) writeRawLocked(raw map[string]any) error {
	// Deterministic key ordering for readable diffs.
	ordered := make(map[string]any, len(raw))
	keys := make([]string, 0, len(raw))
	for k := range raw {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		ordered[k] = raw[k]
	}
	encoded, err := json.MarshalIndent(ordered, "", "  ")
	if err != nil {
		return fmt.Errorf("auth: marshal auth.json: %w", err)
	}
	encoded = append(encoded, '\n')
	return atomicWriteFile(s.path, encoded, 0o600)
}

func parseCredentials(val any) (Credentials, bool) {
	m, ok := val.(map[string]any)
	if !ok {
		return Credentials{}, false
	}
	rawKey, _ := m["api_key"].(string)
	apiKey := strings.TrimSpace(rawKey)
	if apiKey == "" {
		return Credentials{}, false
	}
	rawURL, _ := m["base_url"].(string)
	return Credentials{
		APIKey:  apiKey,
		BaseURL: strings.TrimSpace(rawURL),
	}, true
}

// atomicWriteFile writes data to a temporary file in the same directory,
// fsyncs it, enforces mode permissions, and atomically renames it into place.
func atomicWriteFile(path string, data []byte, mode os.FileMode) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return fmt.Errorf("auth: mkdir %s: %w", dir, err)
	}
	tmp, err := os.CreateTemp(dir, "."+filepath.Base(path)+".tmp-*")
	if err != nil {
		return fmt.Errorf("auth: create temp file: %w", err)
	}
	tmpName := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpName)
		}
	}()

	if err := tmp.Chmod(mode); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("auth: chmod temp file: %w", err)
	}
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("auth: write temp file: %w", err)
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("auth: fsync temp file: %w", err)
	}
	if err := tmp.Close(); err != nil {
		return fmt.Errorf("auth: close temp file: %w", err)
	}
	if err := os.Rename(tmpName, path); err != nil {
		return fmt.Errorf("auth: rename %s -> %s: %w", tmpName, path, err)
	}
	cleanup = false
	return nil
}

func expandPath(p string) string {
	if strings.HasPrefix(p, "~/") {
		if home, err := os.UserHomeDir(); err == nil {
			return filepath.Join(home, p[2:])
		}
	}
	if abs, err := filepath.Abs(p); err == nil {
		return abs
	}
	return p
}
