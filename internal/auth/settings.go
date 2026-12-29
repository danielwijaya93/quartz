package auth

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

const (
	DefaultCompactReserveTokens = 16384
	DefaultKeepRecentTokens     = 32000
	DefaultHeadlessInlineWaitS  = 120
	DefaultEmailAckAfterSeconds = 300
	DefaultTheme                = "quartz-ansi"
	DefaultAgentsProfile        = "default"
)

// CustomProvider configures a user-defined OpenAI-compatible provider.
type CustomProvider struct {
	BaseURL      string   `json:"base_url"`
	APIKeyEnv    string   `json:"api_key_env,omitempty"`
	APIKey       string   `json:"api_key,omitempty"`
	DefaultModel string   `json:"default_model,omitempty"`
	Models       []string `json:"models,omitempty"`
	DefaultEffort string  `json:"default_effort,omitempty"`
}

// Settings holds Quartz user preferences and model defaults.
// Compatible with both ~/.quartz/settings.json (default_provider/default_model/default_effort)
// and legacy ~/.quartz/config.json (provider/model/effort).
type Settings struct {
	DefaultProvider        string                    `json:"default_provider,omitempty"`
	DefaultModel           string                    `json:"default_model,omitempty"`
	DefaultEffort          string                    `json:"default_effort,omitempty"`
	CustomProviders        map[string]CustomProvider `json:"custom_providers,omitempty"`
	CompactReserveTokens   int                       `json:"compact_reserve_tokens"`
	KeepRecentTokens       int                       `json:"keep_recent_tokens"`
	ProgressEvery          int                       `json:"progress_every"`
	HeadlessInlineWaitS    *int                      `json:"headless_inline_wait_s,omitempty"`
	EmailAckAfterSeconds   int                       `json:"email_ack_after_seconds"`
	Notifications          bool                      `json:"notifications"`
	Theme                  string                    `json:"theme"`
	AgentsProfile          string                    `json:"agents_profile"`
	PythonBin              []string                  `json:"python_bin,omitempty"`
}

// DefaultSettings returns Settings populated with Quartz's built-in defaults.
func DefaultSettings() Settings {
	wait := DefaultHeadlessInlineWaitS
	return Settings{
		CompactReserveTokens: DefaultCompactReserveTokens,
		KeepRecentTokens:     DefaultKeepRecentTokens,
		ProgressEvery:        0,
		HeadlessInlineWaitS:  &wait,
		EmailAckAfterSeconds: DefaultEmailAckAfterSeconds,
		Notifications:        true,
		Theme:                DefaultTheme,
		AgentsProfile:        DefaultAgentsProfile,
	}
}

// DefaultSettingsPath resolves the settings file path.
// Precedence: QUARTZ_SETTINGS_FILE > QUARTZ_CONFIG_FILE > ~/.quartz/settings.json (if exists)
// > ~/.quartz/config.json (if exists) > ~/.quartz/settings.json.
func DefaultSettingsPath() string {
	if override := strings.TrimSpace(os.Getenv("QUARTZ_SETTINGS_FILE")); override != "" {
		return expandPath(override)
	}
	if override := strings.TrimSpace(os.Getenv("QUARTZ_CONFIG_FILE")); override != "" {
		return expandPath(override)
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return filepath.Join(".quartz", "settings.json")
	}
	settingsPath := filepath.Join(home, ".quartz", "settings.json")
	if _, err := os.Stat(settingsPath); err == nil {
		return settingsPath
	}
	configPath := filepath.Join(home, ".quartz", "config.json")
	if _, err := os.Stat(configPath); err == nil {
		return configPath
	}
	return settingsPath
}

// LoadSettings reads Settings from path (or DefaultSettingsPath if empty),
// merging over DefaultSettings. A missing file returns DefaultSettings and nil error.
func LoadSettings(path string) (Settings, error) {
	if strings.TrimSpace(path) == "" {
		path = DefaultSettingsPath()
	}
	path = expandPath(path)

	s := DefaultSettings()
	data, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return s, nil
		}
		return s, fmt.Errorf("auth: read settings %s: %w", path, err)
	}

	if err := json.Unmarshal(data, &s); err != nil {
		return DefaultSettings(), fmt.Errorf("auth: parse settings %s: %w", path, err)
	}

	// Accept legacy config.json field names ("provider", "model", "effort").
	var legacy struct {
		Provider string `json:"provider"`
		Model    string `json:"model"`
		Effort   string `json:"effort"`
	}
	if err := json.Unmarshal(data, &legacy); err == nil {
		if s.DefaultProvider == "" && strings.TrimSpace(legacy.Provider) != "" {
			s.DefaultProvider = strings.TrimSpace(legacy.Provider)
		}
		if s.DefaultModel == "" && strings.TrimSpace(legacy.Model) != "" {
			s.DefaultModel = strings.TrimSpace(legacy.Model)
		}
		if s.DefaultEffort == "" && strings.TrimSpace(legacy.Effort) != "" {
			s.DefaultEffort = strings.TrimSpace(legacy.Effort)
		}
	}

	if s.CompactReserveTokens <= 0 {
		s.CompactReserveTokens = DefaultCompactReserveTokens
	}
	if s.KeepRecentTokens <= 0 {
		s.KeepRecentTokens = DefaultKeepRecentTokens
	}
	if strings.TrimSpace(s.Theme) == "" {
		s.Theme = DefaultTheme
	}
	if strings.TrimSpace(s.AgentsProfile) == "" {
		s.AgentsProfile = DefaultAgentsProfile
	}
	return s, nil
}

// SaveSettings atomically writes Settings to path (or DefaultSettingsPath if empty) with 0600 perms.
func SaveSettings(path string, s Settings) error {
	if strings.TrimSpace(path) == "" {
		path = DefaultSettingsPath()
	}
	path = expandPath(path)
	encoded, err := json.MarshalIndent(s, "", "  ")
	if err != nil {
		return fmt.Errorf("auth: marshal settings: %w", err)
	}
	encoded = append(encoded, '\n')
	return atomicWriteFile(path, encoded, 0o600)
}
