package mcp

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

// DefaultTimeoutS is the default per-request timeout in seconds when not configured.
const DefaultTimeoutS = 60

// ServerConfig holds the parsed configuration for a single MCP server.
type ServerConfig struct {
	Name      string            `json:"-"`
	Transport string            `json:"transport,omitempty"`
	Command   string            `json:"command,omitempty"`
	Args      []string          `json:"args,omitempty"`
	Env       map[string]string `json:"env,omitempty"`
	Cwd       string            `json:"cwd,omitempty"`
	URL       string            `json:"url,omitempty"`
	Headers   map[string]string `json:"headers,omitempty"`
	Disabled  bool              `json:"disabled,omitempty"`
	TimeoutS  int               `json:"timeout,omitempty"`
}

type rawConfigFile struct {
	MCPServers map[string]rawServerConfig `json:"mcpServers"`
}

type rawServerConfig struct {
	Transport string            `json:"transport,omitempty"`
	Command   string            `json:"command,omitempty"`
	Args      []string          `json:"args,omitempty"`
	Env       map[string]string `json:"env,omitempty"`
	Cwd       string            `json:"cwd,omitempty"`
	URL       string            `json:"url,omitempty"`
	Headers   map[string]string `json:"headers,omitempty"`
	Enabled   *bool             `json:"enabled,omitempty"`
	Disabled  *bool             `json:"disabled,omitempty"`
	Timeout   float64           `json:"timeout,omitempty"`
}

var envVarRe = regexp.MustCompile(`\$\{([A-Za-z_][A-Za-z0-9_]*)\}`)

// expandEnvVars expands ${VAR} placeholders using os.LookupEnv.
// Unknown variables are left intact to match quartz's Python config loader.
func expandEnvVars(s string) string {
	return envVarRe.ReplaceAllStringFunc(s, func(match string) string {
		name := match[2 : len(match)-1]
		if val, ok := os.LookupEnv(name); ok {
			return val
		}
		return match
	})
}

func expandMap(in map[string]string) map[string]string {
	if len(in) == 0 {
		return nil
	}
	out := make(map[string]string, len(in))
	for k, v := range in {
		out[k] = expandEnvVars(v)
	}
	return out
}

func expandSlice(in []string) []string {
	if len(in) == 0 {
		return nil
	}
	out := make([]string, len(in))
	for i, v := range in {
		out[i] = expandEnvVars(v)
	}
	return out
}

func normalizeTransport(raw, url, command string) string {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "http", "streamable-http", "streamable_http", "sse":
		return "http"
	case "stdio":
		return "stdio"
	}
	if url != "" {
		return "http"
	}
	if command != "" {
		return "stdio"
	}
	return ""
}

func loadConfigFile(path string) (map[string]ServerConfig, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, nil
		}
		return nil, fmt.Errorf("read %s: %w", path, err)
	}

	var raw rawConfigFile
	if err := json.Unmarshal(data, &raw); err != nil {
		return nil, fmt.Errorf("parse %s: %w", path, err)
	}

	if len(raw.MCPServers) == 0 {
		return nil, nil
	}

	out := make(map[string]ServerConfig, len(raw.MCPServers))
	for name, entry := range raw.MCPServers {
		cmd := expandEnvVars(entry.Command)
		url := expandEnvVars(entry.URL)
		disabled := false
		if entry.Disabled != nil && *entry.Disabled {
			disabled = true
		}
		if entry.Enabled != nil && !*entry.Enabled {
			disabled = true
		}
		timeoutS := DefaultTimeoutS
		if entry.Timeout > 0 {
			timeoutS = int(entry.Timeout)
			if timeoutS <= 0 {
				timeoutS = DefaultTimeoutS
			}
		}
		out[name] = ServerConfig{
			Name:      name,
			Transport: normalizeTransport(entry.Transport, url, cmd),
			Command:   cmd,
			Args:      expandSlice(entry.Args),
			Env:       expandMap(entry.Env),
			Cwd:       expandEnvVars(entry.Cwd),
			URL:       url,
			Headers:   expandMap(entry.Headers),
			Disabled:  disabled,
			TimeoutS:  timeoutS,
		}
	}
	return out, nil
}

// LoadConfig loads MCP server configurations from <homeDir>/.quartz/mcp.json
// and merges overrides from <cwd>/.quartz/mcp.json if present.
// Missing config files are ignored. ${ENV_VAR} placeholders are expanded.
func LoadConfig(homeDir, cwd string) (map[string]ServerConfig, error) {
	merged := make(map[string]ServerConfig)

	var globalPath string
	if homeDir != "" {
		globalPath = filepath.Clean(filepath.Join(homeDir, ".quartz", "mcp.json"))
		globalCfgs, err := loadConfigFile(globalPath)
		if err != nil {
			return nil, err
		}
		for k, v := range globalCfgs {
			merged[k] = v
		}
	}

	if cwd != "" {
		projectPath := filepath.Clean(filepath.Join(cwd, ".quartz", "mcp.json"))
		if projectPath != globalPath {
			projCfgs, err := loadConfigFile(projectPath)
			if err != nil {
				return nil, err
			}
			for k, v := range projCfgs {
				merged[k] = v
			}
		}
	}

	return merged, nil
}
