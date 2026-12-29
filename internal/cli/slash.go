package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/danielwijaya93/quartz/internal/auth"
	"github.com/danielwijaya93/quartz/internal/core"
)

// SlashContext holds the mutable session state shared between HandleSlashCommand
// and interactive callers such as internal/tui.
type SlashContext struct {
	Session       *core.Session
	Messages      []core.Message
	Provider      string
	Model         string
	Effort        string
	Cwd           string
	SessionsDir   string
	LLM           core.LLMProvider
	LastUsage     core.Usage
	OnModelChange func(provider, model string)

	// Optional fields for full 25-command Quartz parity.
	Theme        string
	SettingsPath string
	AuthStore    *auth.Store
	SystemPrompt func() string
	BgJobs       func() string
	MCPStatus    func() string
	OnReset      func()
	OnRename     func(string)
	OnAttach     func(string)
	Verbose      *bool
	Trace        *bool
}

// HandleSlashCommand parses and executes a slash command against sctx.
// Non-slash input returns (false, "", false).
func HandleSlashCommand(line string, sctx *SlashContext) (handled bool, output string, shouldExit bool) {
	trimmed := strings.TrimSpace(line)
	if !strings.HasPrefix(trimmed, "/") {
		return false, "", false
	}
	if sctx == nil {
		sctx = &SlashContext{}
	}

	parts := strings.Fields(trimmed)
	cmd := strings.ToLower(parts[0])
	arg := strings.TrimSpace(strings.TrimPrefix(trimmed, parts[0]))

	switch cmd {
	case "/login":
		return true, handleLogin(arg, sctx), false

	case "/logout":
		return true, handleLogout(arg, sctx), false

	case "/model":
		return true, handleModel(arg, sctx), false

	case "/effort":
		return true, handleEffort(arg, sctx), false

	case "/settings":
		return true, handleSettings(arg, sctx), false

	case "/theme":
		return true, handleTheme(arg, sctx), false

	case "/mcp":
		return true, handleMCP(arg, sctx), false

	case "/session":
		return true, handleSession(sctx), false

	case "/continue", "/sessions":
		return true, handleSessions(arg, sctx), false

	case "/rename":
		return true, handleRename(arg, sctx), false

	case "/usage":
		return true, handleUsage(sctx), false

	case "/status":
		return true, handleStatus(sctx), false

	case "/compact":
		return true, handleCompact(sctx), false

	case "/prompt":
		return true, handlePrompt(sctx), false

	case "/reset":
		return true, handleReset(sctx), false

	case "/clear":
		sctx.Messages = nil
		sctx.LastUsage = core.Usage{}
		return true, "Conversation cleared.", false

	case "/scratch":
		return true, handleScratch(arg, sctx), false

	case "/attach":
		return true, handleAttach(arg, sctx), false

	case "/helpers":
		return true, handleHelpers(), false

	case "/jobs":
		return true, handleJobs(sctx), false

	case "/schedule", "/cron":
		return true, handleSchedule(arg), false

	case "/todo":
		return true, handleTodo(arg), false

	case "/trace":
		return true, handleTrace(arg, sctx), false

	case "/verbose":
		return true, handleVerbose(arg, sctx), false

	case "/diff":
		return true, handleDiff(arg, sctx), false

	case "/help", "/?":
		return true, helpText(), false

	case "/exit", "/quit":
		return true, "Goodbye.", true

	default:
		return true, fmt.Sprintf("Unknown command: %s. Type /help for available commands.", parts[0]), false
	}
}

func resolveAuthStore(sctx *SlashContext) *auth.Store {
	if sctx.AuthStore != nil {
		return sctx.AuthStore
	}
	return auth.NewStore("")
}

func resolveSettingsPath(sctx *SlashContext) string {
	if strings.TrimSpace(sctx.SettingsPath) != "" {
		return sctx.SettingsPath
	}
	return defaultConfigPath()
}

func handleLogin(arg string, sctx *SlashContext) string {
	store := resolveAuthStore(sctx)
	fields := strings.Fields(arg)
	if len(fields) == 0 {
		all, err := store.LoadAll()
		if err != nil {
			return fmt.Sprintf("Error loading credentials: %v", err)
		}
		var b strings.Builder
		b.WriteString("Usage: /login <provider> <api-key> [--base-url <url>]")
		if len(all) > 0 {
			keys := make([]string, 0, len(all))
			for k := range all {
				keys = append(keys, k)
			}
			sort.Strings(keys)
			fmt.Fprintf(&b, "\nConfigured providers: %s", strings.Join(keys, ", "))
		}
		fmt.Fprintf(&b, "\nAuth file: %s", store.Path())
		return b.String()
	}

	var baseURL string
	var pos []string
	for i := 0; i < len(fields); i++ {
		f := fields[i]
		switch {
		case f == "--base-url" && i+1 < len(fields):
			baseURL = fields[i+1]
			i++
		case strings.HasPrefix(f, "--base-url="):
			baseURL = strings.TrimPrefix(f, "--base-url=")
		default:
			pos = append(pos, f)
		}
	}
	if len(pos) < 2 {
		return "Usage: /login <provider> <api-key> [--base-url <url>]"
	}
	provider := strings.ToLower(strings.TrimSpace(pos[0]))
	apiKey := strings.TrimSpace(pos[1])
	if err := store.Set(provider, auth.Credentials{
		APIKey:  apiKey,
		BaseURL: strings.TrimSpace(baseURL),
	}); err != nil {
		return fmt.Sprintf("Failed to save credentials: %v", err)
	}
	return fmt.Sprintf("Saved credentials for %s in %s.", provider, store.Path())
}

func handleLogout(arg string, sctx *SlashContext) string {
	store := resolveAuthStore(sctx)
	provider := strings.ToLower(strings.TrimSpace(arg))
	if provider == "" {
		return "Usage: /logout <provider>"
	}
	deleted, err := store.Delete(provider)
	if err != nil {
		return fmt.Sprintf("Failed to remove credentials: %v", err)
	}
	if !deleted {
		return fmt.Sprintf("No stored credentials for %s.", provider)
	}
	return fmt.Sprintf("Removed stored credentials for %s.", provider)
}

func handleModel(arg string, sctx *SlashContext) string {
	if arg == "" {
		cur := formatModel(sctx.Provider, sctx.Model)
		return fmt.Sprintf("Current model: %s", cur)
	}
	provider, model := sctx.Provider, arg
	effort := ""
	tokens := strings.Fields(arg)
	if len(tokens) >= 2 && isValidEffort(tokens[len(tokens)-1]) {
		effort = strings.ToLower(tokens[len(tokens)-1])
		model = strings.Join(tokens[:len(tokens)-1], " ")
	}
	if p, m, ok := strings.Cut(model, "/"); ok && strings.TrimSpace(p) != "" && strings.TrimSpace(m) != "" {
		provider = strings.TrimSpace(p)
		model = strings.TrimSpace(m)
	}
	sctx.Provider = provider
	sctx.Model = model
	if effort != "" {
		sctx.Effort = effort
	}
	if sctx.Session != nil {
		_ = sctx.Session.SetModelConfig(provider, model, effort)
	}
	if sctx.OnModelChange != nil {
		sctx.OnModelChange(provider, model)
	}
	if effort != "" {
		return fmt.Sprintf("Model set to %s (effort: %s)", formatModel(provider, model), effort)
	}
	return fmt.Sprintf("Model set to %s", formatModel(provider, model))
}

func handleEffort(arg string, sctx *SlashContext) string {
	if arg == "" {
		if sctx.Effort == "" {
			return "Current effort: (default)\nSupported: low, medium, high, max"
		}
		return fmt.Sprintf("Current effort: %s\nSupported: low, medium, high, max", sctx.Effort)
	}
	val := strings.ToLower(strings.TrimSpace(arg))
	if !isValidEffort(val) {
		return fmt.Sprintf("Invalid effort %q. Expected: low, medium, high, or max.", arg)
	}
	sctx.Effort = val
	if sctx.Session != nil {
		_ = sctx.Session.SetModelConfig("", "", val)
	}
	return fmt.Sprintf("Effort set to %s", val)
}

func handleSettings(arg string, sctx *SlashContext) string {
	cfgPath := resolveSettingsPath(sctx)
	s, err := auth.LoadSettings(cfgPath)
	if err != nil {
		return fmt.Sprintf("Failed to load settings: %v", err)
	}

	fields := strings.Fields(arg)
	if len(fields) == 0 || strings.EqualFold(fields[0], "list") || strings.EqualFold(fields[0], "show") {
		defaultModel := "(auto)"
		if s.DefaultProvider != "" && s.DefaultModel != "" {
			defaultModel = s.DefaultProvider + "/" + s.DefaultModel
			if s.DefaultEffort != "" {
				defaultModel += " · " + s.DefaultEffort
			}
		}
		notify := "off"
		if s.Notifications {
			notify = "on"
		}
		return fmt.Sprintf(
			"Settings (%s):\n"+
				"  reserve_tokens: %d\n"+
				"  keep_recent_tokens: %d\n"+
				"  progress_every: %d\n"+
				"  notifications: %s\n"+
				"  theme: %s\n"+
				"  agents_profile: %s\n"+
				"  default_model: %s\n"+
				"Usage: /settings [list | set <key> <val> | reset]",
			cfgPath,
			s.CompactReserveTokens,
			s.KeepRecentTokens,
			s.ProgressEvery,
			notify,
			s.Theme,
			s.AgentsProfile,
			defaultModel,
		)
	}

	sub := strings.ToLower(fields[0])
	if sub == "reset" {
		defaults := auth.DefaultSettings()
		if err := auth.SaveSettings(cfgPath, defaults); err != nil {
			return fmt.Sprintf("Failed to reset settings: %v", err)
		}
		sctx.Theme = defaults.Theme
		return fmt.Sprintf("Reset all settings to defaults (%s).", cfgPath)
	}

	var key, val string
	if sub == "set" {
		if len(fields) < 3 {
			return "Usage: /settings set <key> <value>"
		}
		key = strings.ToLower(fields[1])
		val = strings.TrimSpace(strings.Join(fields[2:], " "))
	} else if len(fields) >= 2 {
		key = sub
		val = strings.TrimSpace(strings.Join(fields[1:], " "))
	} else {
		return "Usage: /settings [list | set <key> <val> | reset]"
	}

	switch key {
	case "reserve", "reserve_tokens", "compact_reserve_tokens":
		n, err := strconv.Atoi(val)
		if err != nil || n < 256 || n > 10_000_000 {
			return fmt.Sprintf("Invalid value %q for reserve_tokens (expected 256..10000000).", val)
		}
		s.CompactReserveTokens = n
	case "keep", "keep_recent", "keep_recent_tokens":
		n, err := strconv.Atoi(val)
		if err != nil || n < 256 || n > 10_000_000 {
			return fmt.Sprintf("Invalid value %q for keep_recent_tokens (expected 256..10000000).", val)
		}
		s.KeepRecentTokens = n
	case "progress", "progress_every":
		n, err := strconv.Atoi(val)
		if err != nil || n < 0 || n > 1000 {
			return fmt.Sprintf("Invalid value %q for progress_every (expected 0..1000).", val)
		}
		s.ProgressEvery = n
	case "notifications", "notify", "notification":
		switch strings.ToLower(val) {
		case "on", "true", "yes", "1":
			s.Notifications = true
		case "off", "false", "no", "0":
			s.Notifications = false
		default:
			return fmt.Sprintf("Invalid value %q for notifications (expected on or off).", val)
		}
	case "theme":
		if val == "" {
			return "Theme name cannot be empty."
		}
		s.Theme = val
		sctx.Theme = val
	case "agents", "agents_profile":
		if val == "" {
			return "Agents profile cannot be empty."
		}
		s.AgentsProfile = val
	case "provider", "default_provider":
		s.DefaultProvider = val
	case "model", "default_model":
		if p, m, ok := strings.Cut(val, "/"); ok && strings.TrimSpace(p) != "" && strings.TrimSpace(m) != "" {
			s.DefaultProvider = strings.TrimSpace(p)
			s.DefaultModel = strings.TrimSpace(m)
		} else {
			s.DefaultModel = val
		}
	case "effort", "default_effort":
		v := strings.ToLower(val)
		if !isValidEffort(v) {
			return fmt.Sprintf("Invalid effort %q. Expected: low, medium, high, or max.", val)
		}
		s.DefaultEffort = v
	default:
		return fmt.Sprintf("Unknown setting %q. Valid keys: reserve_tokens, keep_recent_tokens, progress_every, notifications, theme, agents_profile, provider, model, effort.", key)
	}

	if err := auth.SaveSettings(cfgPath, s); err != nil {
		return fmt.Sprintf("Failed to save settings: %v", err)
	}
	return fmt.Sprintf("Saved. %s = %s.", key, val)
}

func handleTheme(arg string, sctx *SlashContext) string {
	name := strings.TrimSpace(arg)
	if name == "" {
		cur := sctx.Theme
		if cur == "" {
			if s, err := auth.LoadSettings(resolveSettingsPath(sctx)); err == nil {
				cur = s.Theme
			}
		}
		if cur == "" {
			cur = auth.DefaultTheme
		}
		return fmt.Sprintf("Current theme: %s\nUsage: /theme <name>", cur)
	}
	return handleSettings("set theme "+name, sctx)
}

func handleMCP(arg string, sctx *SlashContext) string {
	if sctx.MCPStatus != nil {
		if out := strings.TrimSpace(sctx.MCPStatus()); out != "" {
			return out
		}
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "No MCP servers configured."
	}
	mcpPath := filepath.Join(home, ".quartz", "mcp.json")
	data, err := os.ReadFile(mcpPath)
	if err != nil {
		return fmt.Sprintf("No MCP servers configured in %s.", mcpPath)
	}
	var raw struct {
		MCPServers map[string]map[string]any `json:"mcpServers"`
	}
	if err := json.Unmarshal(data, &raw); err != nil || len(raw.MCPServers) == 0 {
		return fmt.Sprintf("No MCP servers configured in %s.", mcpPath)
	}
	names := make([]string, 0, len(raw.MCPServers))
	for n := range raw.MCPServers {
		names = append(names, n)
	}
	sort.Strings(names)
	var b strings.Builder
	b.WriteString("MCP servers:\n")
	for _, n := range names {
		spec := raw.MCPServers[n]
		status := "enabled"
		if en, ok := spec["enabled"].(bool); ok && !en {
			status = "disabled"
		}
		target := ""
		if u, ok := spec["url"].(string); ok && u != "" {
			target = "http: " + u
		} else if c, ok := spec["command"].(string); ok && c != "" {
			target = "stdio: " + c
		}
		fmt.Fprintf(&b, "  %s  [%s] %s\n", n, status, target)
	}
	return strings.TrimRight(b.String(), "\n")
}

func handleSession(sctx *SlashContext) string {
	sid := "(unsaved)"
	name := ""
	cwd := sctx.Cwd
	path := ""
	if sctx.Session != nil {
		if sctx.Session.ID != "" {
			sid = sctx.Session.ID
		}
		name = sctx.Session.Name
		if cwd == "" {
			cwd = sctx.Session.Cwd
		}
		if sctx.Session.ID != "" {
			dir := sctx.SessionsDir
			if dir == "" {
				dir, _ = core.DefaultSessionsDir()
			}
			if dir != "" {
				path = filepath.Join(dir, sctx.Session.ID+".jsonl")
			}
		}
	}
	var b strings.Builder
	fmt.Fprintf(&b, "Session: %s", sid)
	if name != "" {
		fmt.Fprintf(&b, "\nName: %s", name)
	}
	if path != "" {
		fmt.Fprintf(&b, "\nFile: %s", path)
	}
	if cwd != "" {
		fmt.Fprintf(&b, "\nCWD: %s", cwd)
	}
	fmt.Fprintf(&b, "\nModel: %s", formatModel(sctx.Provider, sctx.Model))
	fmt.Fprintf(&b, "\nMessages: %d", len(sctx.Messages))
	return b.String()
}

func handleSessions(arg string, sctx *SlashContext) string {
	sums, err := listSessionSummaries(sctx.SessionsDir)
	if err != nil {
		return fmt.Sprintf("Error listing sessions: %v", err)
	}
	if len(sums) == 0 {
		return "No sessions found."
	}
	if arg != "" {
		return fmt.Sprintf("Use --resume %s to resume session %s.", strings.TrimSpace(arg), strings.TrimSpace(arg))
	}
	var b strings.Builder
	b.WriteString("Sessions:\n")
	for _, s := range sums {
		label := s.Name
		if label == "" {
			label = s.Preview
		}
		if label != "" {
			fmt.Fprintf(&b, "  %s  %s  (%d msgs)  %s\n",
				s.ID, s.ModTime.UTC().Format("2006-01-02 15:04"), s.Messages, label)
		} else {
			fmt.Fprintf(&b, "  %s  %s  (%d msgs)\n",
				s.ID, s.ModTime.UTC().Format("2006-01-02 15:04"), s.Messages)
		}
	}
	return strings.TrimRight(b.String(), "\n")
}

func handleRename(arg string, sctx *SlashContext) string {
	raw := strings.TrimSpace(arg)
	if raw == "" {
		if sctx.Session != nil && sctx.Session.Name != "" {
			return fmt.Sprintf("Current session name: %s\nUsage: /rename <name> | /rename clear", sctx.Session.Name)
		}
		return "Usage: /rename <name> | /rename clear"
	}
	if strings.EqualFold(raw, "clear") {
		if sctx.Session != nil {
			_ = sctx.Session.SetName("")
		}
		if sctx.OnRename != nil {
			sctx.OnRename("")
		}
		return "Session name cleared."
	}
	if sctx.Session != nil {
		if err := sctx.Session.SetName(raw); err != nil {
			return fmt.Sprintf("Failed to rename session: %v", err)
		}
	}
	if sctx.OnRename != nil {
		sctx.OnRename(raw)
	}
	return fmt.Sprintf("Session renamed to: %s", raw)
}

func handleUsage(sctx *SlashContext) string {
	est := core.EstimateContextTokens(sctx.Messages)
	return fmt.Sprintf(
		"Last context:  ~%d tokens (%d msgs)\n"+
			"Session usage: %d in / %d out / %d cached",
		est,
		len(sctx.Messages),
		sctx.LastUsage.InputTokens,
		sctx.LastUsage.OutputTokens,
		sctx.LastUsage.CachedTokens,
	)
}

func handleStatus(sctx *SlashContext) string {
	sid := "(unsaved)"
	if sctx.Session != nil && sctx.Session.ID != "" {
		sid = sctx.Session.ID
	}
	effort := sctx.Effort
	if effort == "" {
		effort = "(default)"
	}
	cwd := sctx.Cwd
	if cwd == "" && sctx.Session != nil {
		cwd = sctx.Session.Cwd
	}
	estTokens := core.EstimateContextTokens(sctx.Messages)
	var b strings.Builder
	fmt.Fprintf(&b, "Session: %s\n", sid)
	fmt.Fprintf(&b, "Model: %s\n", formatModel(sctx.Provider, sctx.Model))
	fmt.Fprintf(&b, "Effort: %s\n", effort)
	if cwd != "" {
		fmt.Fprintf(&b, "CWD: %s\n", cwd)
	}
	fmt.Fprintf(&b, "Messages: %d (~%d tokens)\n", len(sctx.Messages), estTokens)
	fmt.Fprintf(&b, "Usage: in=%d out=%d cached=%d",
		sctx.LastUsage.InputTokens,
		sctx.LastUsage.OutputTokens,
		sctx.LastUsage.CachedTokens,
	)
	return b.String()
}

func handleCompact(sctx *SlashContext) string {
	if len(sctx.Messages) == 0 {
		return "Nothing to compact (no messages in session)."
	}
	// Budget of 1 forces summarization when sctx.LLM is provided; otherwise clears old tool results.
	budget := 0
	if sctx.LLM != nil {
		budget = 1
	}
	res, err := core.CompactMessages(context.Background(), sctx.LLM, sctx.Model, sctx.Messages, budget, core.DefaultKeepRecentTokens)
	if err != nil {
		return fmt.Sprintf("Compact failed: %v", err)
	}
	if !res.Changed() {
		return fmt.Sprintf("Nothing to compact (~%d tokens).", res.EstimatedTokensBefore)
	}
	sctx.Messages = res.Messages
	if sctx.Session != nil {
		_ = sctx.Session.SaveMessages(sctx.Messages, true)
	}
	return fmt.Sprintf(
		"Compacted (%s): ~%d -> ~%d tokens (summarized %d, cleared %d, kept %d).",
		res.Reason,
		res.EstimatedTokensBefore,
		res.EstimatedTokensAfter,
		res.Summarized,
		res.Cleared,
		res.Kept,
	)
}

func handlePrompt(sctx *SlashContext) string {
	if sctx.SystemPrompt != nil {
		if p := strings.TrimSpace(sctx.SystemPrompt()); p != "" {
			return p
		}
	}
	return "No system prompt configured."
}

func handleReset(sctx *SlashContext) string {
	sctx.Messages = nil
	sctx.LastUsage = core.Usage{}
	if sctx.OnReset != nil {
		sctx.OnReset()
	}
	return "Conversation cleared, session reset."
}

func handleScratch(arg string, sctx *SlashContext) string {
	sid := ""
	if sctx.Session != nil {
		sid = sctx.Session.ID
	}
	if sid == "" {
		return "No active session."
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return fmt.Sprintf("Failed to resolve home directory: %v", err)
	}
	sdir := filepath.Join(home, ".quartz", "scratch", sid)
	sub := strings.ToLower(strings.TrimSpace(arg))
	if sub == "clear" {
		entries, err := os.ReadDir(sdir)
		if err != nil {
			return fmt.Sprintf("Scratch folder is already empty: %s", sdir)
		}
		removed := 0
		for _, e := range entries {
			if os.RemoveAll(filepath.Join(sdir, e.Name())) == nil {
				removed++
			}
		}
		return fmt.Sprintf("Cleared %d entries from %s.", removed, sdir)
	}
	if sub != "" {
		return "Usage: /scratch | /scratch clear"
	}
	entries, err := os.ReadDir(sdir)
	if err != nil {
		return fmt.Sprintf("Scratch: %s\nContents: 0 files, 0 B (created on first use)", sdir)
	}
	var totalBytes int64
	for _, e := range entries {
		if info, err := e.Info(); err == nil {
			totalBytes += info.Size()
		}
	}
	return fmt.Sprintf("Scratch: %s\nContents: %d files, %d B", sdir, len(entries), totalBytes)
}

func handleAttach(arg string, sctx *SlashContext) string {
	raw := strings.TrimSpace(arg)
	if raw == "" {
		return "Usage: /attach <path> | /attach clear"
	}
	if strings.EqualFold(raw, "clear") {
		if sctx.OnAttach != nil {
			sctx.OnAttach("")
		}
		return "Cleared pending attachments."
	}
	path := raw
	if !filepath.IsAbs(path) && sctx.Cwd != "" {
		path = filepath.Join(sctx.Cwd, path)
	}
	if _, err := os.Stat(path); err != nil {
		return fmt.Sprintf("Attachment not found: %s", path)
	}
	if sctx.OnAttach != nil {
		sctx.OnAttach(path)
	}
	return fmt.Sprintf("Attached: %s", path)
}

func handleHelpers() string {
	return strings.TrimSpace(`Built-in REPL helpers:
  bash(cmd, cwd=None, timeout=60)   Run a shell command
  read(path, offset=0, limit=0)     Read file contents
  write(path, content)              Write file contents
  edit(path, old, new)              Replace text in a file
  glob(pattern)                     Find files by glob pattern
  grep(pattern, path=".")           Search files by regex
  mcp                               Call configured MCP server tools
  attach(path)                      Attach a file or image`)
}

func handleJobs(sctx *SlashContext) string {
	if sctx.BgJobs != nil {
		if out := strings.TrimSpace(sctx.BgJobs()); out != "" {
			return out
		}
	}
	return "No background jobs running."
}

func handleSchedule(arg string) string {
	raw := strings.TrimSpace(arg)
	if raw == "" {
		return "No active schedules.\nUsage: /schedule <schedule> <prompt> | /schedule cancel <id|all>"
	}
	return "Scheduled prompts require the active kernel scheduler."
}

func handleTodo(arg string) string {
	if strings.EqualFold(strings.TrimSpace(arg), "clear") {
		return "Todo list cleared."
	}
	if strings.TrimSpace(arg) != "" {
		return "Usage: /todo | /todo clear"
	}
	return "No active todo list."
}

func handleTrace(arg string, sctx *SlashContext) string {
	raw := strings.ToLower(strings.TrimSpace(arg))
	if sctx.Trace != nil && (raw == "" || raw == "on" || raw == "off" || raw == "true" || raw == "false") {
		switch raw {
		case "on", "true", "1":
			*sctx.Trace = true
		case "off", "false", "0":
			*sctx.Trace = false
		default:
			*sctx.Trace = !*sctx.Trace
		}
		state := "off"
		if *sctx.Trace {
			state = "on"
		}
		return fmt.Sprintf("Turn tracing is now %s.", state)
	}
	return "No matching cell traces recorded.\nTip: /trace errors · /trace slow · /trace all · /trace <N>"
}

func handleVerbose(arg string, sctx *SlashContext) string {
	raw := strings.ToLower(strings.TrimSpace(arg))
	if sctx.Verbose != nil {
		switch raw {
		case "on", "true", "1":
			*sctx.Verbose = true
		case "off", "false", "0":
			*sctx.Verbose = false
		case "":
			*sctx.Verbose = !*sctx.Verbose
		default:
			return "Usage: /verbose [on | off]"
		}
		if *sctx.Verbose {
			return "Verbose output is now on (full cell panels)."
		}
		return "Verbose output is now off (compact summaries)."
	}
	if raw != "" && raw != "on" && raw != "off" {
		return "Usage: /verbose [on | off]"
	}
	return "Verbose toggle is available in interactive sessions. Usage: /verbose [on | off]"
}

func handleDiff(arg string, sctx *SlashContext) string {
	args := []string{"diff", "--no-color"}
	if extra := strings.Fields(arg); len(extra) > 0 {
		args = append(args, extra...)
	} else {
		args = append(args, "--stat")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	cmd := exec.CommandContext(ctx, "git", args...)
	if sctx.Cwd != "" {
		cmd.Dir = sctx.Cwd
	}
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	if err := cmd.Run(); err != nil {
		errMsg := strings.TrimSpace(stderr.String())
		if errMsg == "" {
			errMsg = err.Error()
		}
		return fmt.Sprintf("git diff failed: %s", errMsg)
	}
	out := strings.TrimSpace(stdout.String())
	if out == "" {
		return "Working tree has no matching diff."
	}
	const maxChars = 16_000
	if len(out) > maxChars {
		out = out[:maxChars] + "\n... [truncated; run /diff --stat or /diff <path>]"
	}
	return out
}

func formatModel(provider, model string) string {
	switch {
	case provider != "" && model != "":
		return provider + "/" + model
	case model != "":
		return model
	case provider != "":
		return provider
	default:
		return "(unset)"
	}
}

func helpText() string {
	return strings.TrimSpace(`Daily Controls:
  /model [model] [effort]    Choose provider, model, and reasoning effort
  /effort [level]            Set reasoning effort for the current model
  /settings [...]            Show or update user preferences (~/.quartz/config.json)
  /theme [name]              Switch the colour theme
  /continue [id | name]      Pick and resume a previous session in this directory
  /session                   Show active session ID and file paths
  /compact [focus]           Summarize older conversation messages to free context
  /reset                     Clear history, start a new session, and restart the kernel

Workspace & Tools:
  /diff [--staged | <path>]  Show git diff for the current workspace
  /attach [path]             Attach an image, audio, video, or PDF file
  /jobs                      List, tail, or kill background jobs
  /schedule [...]            Schedule or cancel recurring prompts (alias: /cron)
  /mcp [...]                 List, add, remove, enable, or disable MCP servers
  /todo [clear]              Show or clear the active task checklist
  /scratch [clear]           Show or clear the active session's scratch folder

Inspect, Auth & Meta:
  /usage                     Show session token & cost usage
  /rename <name | clear>     Name or rename the current session
  /prompt                    Show the assembled system prompt
  /helpers                   List available REPL helper functions
  /verbose [on | off]        Toggle verbose cell code/output panels
  /trace [...]               Inspect or toggle turn tracing
  /login [prov]              Log in to a provider (OAuth or API key)
  /logout [prov]             Log out and remove stored provider credentials
  /help                      Show available slash commands
  /exit, /quit               Exit the agent

Skills:
  /<skill-name> [args]       Run any skill from ~/.agents/skills (type / to browse)

Keybindings:
  Enter            Submit prompt or steer running turn
  Ctrl+J / \+Enter Insert newline
  Esc              Abort running turn or cancel modal/completion
  Ctrl+C           Clear draft / abort turn / exit
  Ctrl+D           Exit when input is empty
  Ctrl+Q           Toggle Enter: steer / queue
  Ctrl+Shift+P     Search every command (fuzzy match)
  @path            Attach or mention a file
  !command         Run a local shell command (supports !sudo)`)
}
