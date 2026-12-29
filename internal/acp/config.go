package acp

import (
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

var envVarRe = regexp.MustCompile(`\$\{([A-Za-z_][A-Za-z0-9_]*)\}`)

// DefaultConfigPath returns the active ACP config path (ACP_CONFIG or ~/.quartz/acp.json).
func DefaultConfigPath() string {
	if envCfg := strings.TrimSpace(os.Getenv("ACP_CONFIG")); envCfg != "" {
		return filepath.Clean(expandUser(envCfg))
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return filepath.Join(".quartz", "acp.json")
	}
	return filepath.Join(home, ".quartz", "acp.json")
}

// ExpandEnvVars expands ${VAR} placeholders using env (or os.Getenv if env is nil).
func ExpandEnvVars(value string, env map[string]string) string {
	return envVarRe.ReplaceAllStringFunc(value, func(match string) string {
		key := match[2 : len(match)-1]
		if env != nil {
			if v, ok := env[key]; ok {
				return v
			}
			return match
		}
		if v, ok := os.LookupEnv(key); ok {
			return v
		}
		return match
	})
}

// LoadRawConfig reads the raw ACP config JSON object; returns an empty map when missing or malformed.
func LoadRawConfig(configPath string) map[string]any {
	path := configPath
	if path == "" {
		path = DefaultConfigPath()
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return map[string]any{}
	}
	var raw map[string]any
	if err := json.Unmarshal(data, &raw); err != nil || raw == nil {
		return map[string]any{}
	}
	return raw
}

// ConfigFromMap coerces a raw config map into an AcpConfig field by field.
// Missing or invalid fields fall back to defaults.
func ConfigFromMap(raw map[string]any) AcpConfig {
	cfg := DefaultConfig()
	if raw == nil {
		return cfg
	}
	cfg.Enabled = coerceBool(raw["enabled"], cfg.Enabled)
	if cmd := coerceText(raw["command"], cfg.Command); cmd != "" {
		cfg.Command = ExpandEnvVars(cmd, nil)
	}
	if argsRaw, ok := raw["args"].([]any); ok {
		args := make([]string, 0, len(argsRaw))
		for _, item := range argsRaw {
			if s, ok := item.(string); ok {
				args = append(args, ExpandEnvVars(s, nil))
			}
		}
		cfg.Args = args
	}
	cfg.Agent = coerceText(raw["agent"], cfg.Agent)
	cfg.Model = coerceText(raw["model"], cfg.Model)
	cfg.ThoughtLevel = coerceText(raw["thought_level"], cfg.ThoughtLevel)
	if mode := coerceText(raw["mode"], cfg.Mode); mode != "" {
		cfg.Mode = mode
	}
	cfg.TimeoutS = coerceTimeout(raw["timeout_s"], cfg.TimeoutS, 5.0, 86400.0)
	// Cancel grace stays bounded to fit comfortably inside gateway shutdown grace.
	cfg.CancelGraceS = coerceTimeout(raw["cancel_grace_s"], cfg.CancelGraceS, 0.1, 3.0)
	cfg.IdleProcessTimeoutS = coerceTimeout(raw["idle_process_timeout_s"], cfg.IdleProcessTimeoutS, 0.0, 86400.0)
	cfg.PermissionPolicy = coercePolicy(raw["permission_policy"])
	return cfg
}

// LoadConfig loads the ACP bridge config from configPath (or DefaultConfigPath if empty),
// defaulting every missing or invalid field.
func LoadConfig(configPath string) AcpConfig {
	return ConfigFromMap(LoadRawConfig(configPath))
}

func coerceBool(v any, def bool) bool {
	if b, ok := v.(bool); ok {
		return b
	}
	return def
}

func coerceText(v any, def string) string {
	if s, ok := v.(string); ok {
		trimmed := strings.TrimSpace(s)
		if trimmed != "" {
			return trimmed
		}
	}
	return def
}

func coerceTimeout(v any, def, minVal, maxVal float64) float64 {
	var num float64
	switch t := v.(type) {
	case float64:
		num = t
	case int:
		num = float64(t)
	case int64:
		num = float64(t)
	case json.Number:
		f, err := t.Float64()
		if err != nil {
			return def
		}
		num = f
	default:
		return def
	}
	if math.IsNaN(num) || math.IsInf(num, 0) {
		return def
	}
	if num < minVal {
		return minVal
	}
	if num > maxVal {
		return maxVal
	}
	return num
}

func coercePolicy(raw any) PermissionPolicy {
	p := DefaultPermissionPolicy()
	m, ok := raw.(map[string]any)
	if !ok {
		return p
	}
	p.Read = coerceBool(m["read"], p.Read)
	p.Search = coerceBool(m["search"], p.Search)
	p.Think = coerceBool(m["think"], p.Think)
	p.Fetch = coerceBool(m["fetch"], p.Fetch)
	p.Edit = coerceBool(m["edit"], p.Edit)
	p.Delete = coerceBool(m["delete"], p.Delete)
	p.Move = coerceBool(m["move"], p.Move)
	p.Execute = coerceBool(m["execute"], p.Execute)
	p.Other = coerceBool(m["other"], p.Other)
	return p
}
