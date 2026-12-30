package cli

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/danielwijaya93/quartz/internal/auth"
	"github.com/danielwijaya93/quartz/internal/core"
)

// RunSubcommand dispatches `quartz sessions`, `quartz auth`, and `quartz config`.
func RunSubcommand(cmd string, args []string, stdout, stderr io.Writer) int {
	if stdout == nil {
		stdout = os.Stdout
	}
	if stderr == nil {
		stderr = os.Stderr
	}
	switch cmd {
	case "sessions":
		return runSessionsCmd(args, stdout, stderr, "")
	case "auth":
		return runAuthCmd(args, stdout, stderr, "")
	case "config":
		return runConfigCmd(args, stdout, stderr, "")
	case "mcp":
		return runMCPCmd(args, stdout, stderr, "")
	case "acp":
		return runACPCmd(args, stdout, stderr)
	case "docs":
		return runDocsCmd(args, stdout, stderr)
	default:
		fmt.Fprintf(stderr, "Error: unknown subcommand %q (expected sessions, auth, config, mcp, acp, or docs)\n", cmd)
		return 2
	}
}

// ---------------------------------------------------------------------------
// sessions
// ---------------------------------------------------------------------------

type sessionSummary struct {
	ID       string
	Name     string
	Preview  string
	Messages int
	ModTime  time.Time
}

func listSessionSummaries(sessionsDir string) ([]sessionSummary, error) {
	if strings.TrimSpace(sessionsDir) == "" {
		var err error
		sessionsDir, err = core.DefaultSessionsDir()
		if err != nil {
			return nil, err
		}
	}
	entries, err := os.ReadDir(sessionsDir)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}

	var out []sessionSummary
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".jsonl") {
			continue
		}
		id := strings.TrimSuffix(entry.Name(), ".jsonl")
		info, err := entry.Info()
		if err != nil {
			continue
		}
		sum := sessionSummary{
			ID:      id,
			ModTime: info.ModTime(),
		}
		if s, msgs, err := core.LoadSession(id, sessionsDir); err == nil {
			sum.Name = s.Name
			sum.Messages = len(msgs)
			for _, m := range msgs {
				if m.Role == core.RoleUser {
					txt := strings.Join(strings.Fields(m.TextContent()), " ")
					if len(txt) > 60 {
						txt = txt[:57] + "..."
					}
					sum.Preview = txt
					break
				}
			}
		}
		out = append(out, sum)
	}
	sort.Slice(out, func(i, j int) bool {
		if !out[i].ModTime.Equal(out[j].ModTime) {
			return out[i].ModTime.After(out[j].ModTime)
		}
		return out[i].ID > out[j].ID
	})
	return out, nil
}

func validateSessionID(id string) error {
	id = strings.TrimSpace(id)
	if id == "" || id == "." || id == ".." ||
		strings.ContainsAny(id, "/\\\x00") ||
		filepath.Base(id) != id {
		return fmt.Errorf("invalid session ID %q", id)
	}
	return nil
}

func runSessionsCmd(args []string, stdout, stderr io.Writer, sessionsDir string) int {
	if strings.TrimSpace(sessionsDir) == "" {
		var err error
		sessionsDir, err = core.DefaultSessionsDir()
		if err != nil {
			fmt.Fprintf(stderr, "Error: %v\n", err)
			return 1
		}
	}

	action := "list"
	var rest []string
	if len(args) > 0 {
		action = args[0]
		rest = args[1:]
	}

	switch action {
	case "list":
		sums, err := listSessionSummaries(sessionsDir)
		if err != nil {
			fmt.Fprintf(stderr, "Error: list sessions: %v\n", err)
			return 1
		}
		if len(sums) == 0 {
			fmt.Fprintln(stdout, "No sessions found.")
			return 0
		}
		for _, s := range sums {
			label := s.Name
			if label == "" {
				label = s.Preview
			}
			if label != "" {
				fmt.Fprintf(stdout, "%s  %s  (%d msgs)  %s\n",
					s.ID,
					s.ModTime.UTC().Format("2006-01-02 15:04"),
					s.Messages,
					label,
				)
			} else {
				fmt.Fprintf(stdout, "%s  %s  (%d msgs)\n",
					s.ID,
					s.ModTime.UTC().Format("2006-01-02 15:04"),
					s.Messages,
				)
			}
		}
		return 0

	case "show":
		if len(rest) < 1 {
			fmt.Fprintln(stderr, "Usage: quartz sessions show <id>")
			return 2
		}
		id := strings.TrimSpace(rest[0])
		if err := validateSessionID(id); err != nil {
			fmt.Fprintf(stderr, "Error: %v\n", err)
			return 2
		}
		s, msgs, err := core.LoadSession(id, sessionsDir)
		if err != nil {
			fmt.Fprintf(stderr, "Error: session %q not found: %v\n", id, err)
			return 1
		}
		fmt.Fprintf(stdout, "Session: %s\n", s.ID)
		if s.Name != "" {
			fmt.Fprintf(stdout, "Name: %s\n", s.Name)
		}
		if s.Cwd != "" {
			fmt.Fprintf(stdout, "CWD: %s\n", s.Cwd)
		}
		if s.Origin != "" {
			fmt.Fprintf(stdout, "Origin: %s\n", s.Origin)
		}
		if s.CreatedAt != "" {
			fmt.Fprintf(stdout, "Created: %s\n", s.CreatedAt)
		}
		if s.Provider != "" || s.Model != "" || s.Effort != "" {
			fmt.Fprintf(stdout, "Model: %s/%s (effort: %s)\n", s.Provider, s.Model, s.Effort)
		}
		if s.ACPSessionID != "" {
			fmt.Fprintf(stdout, "ACP Session: %s\n", s.ACPSessionID)
		}
		fmt.Fprintf(stdout, "Messages: %d\n", len(msgs))
		for _, m := range msgs {
			txt := m.TextContent()
			if txt == "" && len(m.ToolCalls) > 0 {
				var names []string
				for _, tc := range m.ToolCalls {
					names = append(names, tc.Function.Name)
				}
				txt = "[tool_calls: " + strings.Join(names, ", ") + "]"
			}
			fmt.Fprintf(stdout, "\n[%s]\n%s\n", m.Role, txt)
		}
		return 0

	case "delete":
		if len(rest) < 1 {
			fmt.Fprintln(stderr, "Usage: quartz sessions delete <id>")
			return 2
		}
		id := strings.TrimSpace(rest[0])
		if err := validateSessionID(id); err != nil {
			fmt.Fprintf(stderr, "Error: %v\n", err)
			return 2
		}
		jsonlPath := filepath.Join(sessionsDir, id+".jsonl")
		if err := os.Remove(jsonlPath); err != nil {
			if errors.Is(err, os.ErrNotExist) {
				fmt.Fprintf(stderr, "Error: session %q not found\n", id)
				return 1
			}
			fmt.Fprintf(stderr, "Error: delete session %q: %v\n", id, err)
			return 1
		}
		_ = os.Remove(filepath.Join(sessionsDir, id+".lock"))
		fmt.Fprintf(stdout, "Deleted session %s\n", id)
		return 0

	default:
		fmt.Fprintf(stderr, "Error: unknown sessions action %q (expected list, show, or delete)\n", action)
		return 2
	}
}

// ---------------------------------------------------------------------------
// auth
// ---------------------------------------------------------------------------

func runAuthCmd(args []string, stdout, stderr io.Writer, authPath string) int {
	if len(args) == 0 {
		fmt.Fprintln(stderr, "Usage: quartz auth <list|status|set <provider> <api-key> [--base-url <url>]|login <provider> <api-key>|delete|logout <provider>>")
		return 2
	}
	store := auth.NewStore(authPath)
	action := args[0]
	rest := args[1:]

	switch action {
	case "list", "status":
		all, err := store.LoadAll()
		if err != nil {
			fmt.Fprintf(stderr, "Error: load auth: %v\n", err)
			return 1
		}
		if len(all) == 0 {
			fmt.Fprintln(stdout, "No stored credentials.")
			return 0
		}
		keys := make([]string, 0, len(all))
		for k := range all {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, k := range keys {
			creds := all[k]
			if creds.BaseURL != "" {
				fmt.Fprintf(stdout, "%s  api_key  (base_url: %s)\n", k, creds.BaseURL)
			} else {
				fmt.Fprintf(stdout, "%s  api_key\n", k)
			}
		}
		return 0

	case "set", "login":
		var (
			baseURL    string
			positional []string
		)
		for i := 0; i < len(rest); i++ {
			a := rest[i]
			switch {
			case a == "--base-url":
				if i+1 >= len(rest) {
					fmt.Fprintln(stderr, "Error: --base-url requires a value")
					return 2
				}
				baseURL = rest[i+1]
				i++
			case strings.HasPrefix(a, "--base-url="):
				baseURL = strings.TrimPrefix(a, "--base-url=")
			default:
				positional = append(positional, a)
			}
		}
		if len(positional) < 2 {
			fmt.Fprintln(stderr, "Usage: quartz auth set <provider> <api-key> [--base-url <url>]")
			return 2
		}
		provider := strings.TrimSpace(positional[0])
		apiKey := strings.TrimSpace(positional[1])
		if err := store.Set(provider, auth.Credentials{
			APIKey:  apiKey,
			BaseURL: strings.TrimSpace(baseURL),
		}); err != nil {
			fmt.Fprintf(stderr, "Error: %v\n", err)
			return 1
		}
		fmt.Fprintf(stdout, "Saved credentials for %s\n", provider)
		return 0

	case "delete", "logout":
		if len(rest) < 1 {
			fmt.Fprintln(stderr, "Usage: quartz auth delete <provider>")
			return 2
		}
		provider := strings.TrimSpace(rest[0])
		deleted, err := store.Delete(provider)
		if err != nil {
			fmt.Fprintf(stderr, "Error: %v\n", err)
			return 1
		}
		if !deleted {
			fmt.Fprintf(stderr, "Error: no stored credentials for %q\n", provider)
			return 1
		}
		fmt.Fprintf(stdout, "Deleted credentials for %s\n", provider)
		return 0

	default:
		fmt.Fprintf(stderr, "Error: unknown auth action %q (expected list, status, set, login, delete, or logout)\n", action)
		return 2
	}
}

// ---------------------------------------------------------------------------
// config
// ---------------------------------------------------------------------------

func defaultConfigPath() string {
	if override := strings.TrimSpace(os.Getenv("QUARTZ_CONFIG_FILE")); override != "" {
		return override
	}
	if override := strings.TrimSpace(os.Getenv("QUARTZ_SETTINGS_FILE")); override != "" {
		return override
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return filepath.Join(".quartz", "config.json")
	}
	return filepath.Join(home, ".quartz", "config.json")
}

func readConfigMap(path string) (map[string]any, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return map[string]any{}, nil
		}
		return nil, err
	}
	if strings.TrimSpace(string(data)) == "" {
		return map[string]any{}, nil
	}
	var m map[string]any
	if err := json.Unmarshal(data, &m); err != nil {
		return nil, err
	}
	if m == nil {
		m = map[string]any{}
	}
	return m, nil
}

func writeConfigMap(path string, m map[string]any) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	data, err := json.MarshalIndent(m, "", "  ")
	if err != nil {
		return err
	}
	data = append(data, '\n')
	tmp, err := os.CreateTemp(dir, ".config.json.tmp-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpName)
		}
	}()
	if err := tmp.Chmod(0o600); err != nil {
		_ = tmp.Close()
		return err
	}
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmpName, path); err != nil {
		return err
	}
	cleanup = false
	return nil
}

func isValidEffort(e string) bool {
	switch strings.ToLower(strings.TrimSpace(e)) {
	case "low", "medium", "high", "xhigh", "max":
		return true
	default:
		return false
	}
}

func runConfigCmd(args []string, stdout, stderr io.Writer, configPath string) int {
	if strings.TrimSpace(configPath) == "" {
		configPath = defaultConfigPath()
	}
	if len(args) == 0 {
		fmt.Fprintln(stderr, "Usage: quartz config <show|get <key>|set <key> <value>>")
		return 2
	}

	action := args[0]
	rest := args[1:]

	switch action {
	case "show":
		m, err := readConfigMap(configPath)
		if err != nil {
			fmt.Fprintf(stderr, "Error: read config %s: %v\n", configPath, err)
			return 1
		}
		for _, key := range []string{"provider", "model", "effort"} {
			val := ""
			if v, ok := m[key].(string); ok {
				val = v
			}
			fmt.Fprintf(stdout, "%s: %s\n", key, val)
		}
		return 0

	case "get":
		if len(rest) < 1 {
			fmt.Fprintln(stderr, "Usage: quartz config get <key>")
			return 2
		}
		m, err := readConfigMap(configPath)
		if err != nil {
			fmt.Fprintf(stderr, "Error: read config %s: %v\n", configPath, err)
			return 1
		}
		key := strings.TrimSpace(rest[0])
		if v, ok := m[key]; ok {
			fmt.Fprintln(stdout, v)
			return 0
		}
		return 1

	case "set":
		if len(rest) < 2 {
			fmt.Fprintln(stderr, "Usage: quartz config set <provider|model|effort> <value>")
			return 2
		}
		key := strings.TrimSpace(rest[0])
		val := strings.TrimSpace(rest[1])
		switch key {
		case "provider", "model":
			if val == "" {
				fmt.Fprintf(stderr, "Error: %s must not be empty\n", key)
				return 2
			}
		case "effort":
			val = strings.ToLower(val)
			if !isValidEffort(val) {
				fmt.Fprintf(stderr, "Error: invalid effort %q (expected low, medium, high, xhigh, or max)\n", val)
				return 2
			}
		default:
			fmt.Fprintf(stderr, "Error: unknown config key %q (expected provider, model, or effort)\n", key)
			return 2
		}
		m, err := readConfigMap(configPath)
		if err != nil {
			fmt.Fprintf(stderr, "Error: read config %s: %v\n", configPath, err)
			return 1
		}
		m[key] = val
		if err := writeConfigMap(configPath, m); err != nil {
			fmt.Fprintf(stderr, "Error: write config %s: %v\n", configPath, err)
			return 1
		}
		fmt.Fprintf(stdout, "Set %s = %s\n", key, val)
		return 0

	default:
		fmt.Fprintf(stderr, "Error: unknown config action %q (expected show, get, or set)\n", action)
		return 2
	}
}
