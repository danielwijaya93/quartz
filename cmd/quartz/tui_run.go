package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/danielwijaya93/quartz/internal/auth"
	"github.com/danielwijaya93/quartz/internal/background"
	"github.com/danielwijaya93/quartz/internal/cli"
	"github.com/danielwijaya93/quartz/internal/core"
	"github.com/danielwijaya93/quartz/internal/kernel"
	"github.com/danielwijaya93/quartz/internal/mcp"
	"github.com/danielwijaya93/quartz/internal/providers"
	"github.com/danielwijaya93/quartz/internal/tools"
	"github.com/danielwijaya93/quartz/internal/tui"
)

func loadConfiguredTheme() string {
	home, err := os.UserHomeDir()
	if err != nil {
		return tui.DefaultTheme
	}
	for _, name := range []string{"config.json", "settings.json"} {
		raw, err := os.ReadFile(filepath.Join(home, ".quartz", name))
		if err != nil {
			continue
		}
		var m map[string]any
		if json.Unmarshal(raw, &m) == nil {
			if t, ok := m["theme"].(string); ok && strings.TrimSpace(t) != "" {
				return strings.TrimSpace(t)
			}
		}
	}
	return tui.DefaultTheme
}

func saveConfiguredTheme(theme string) {
	home, err := os.UserHomeDir()
	if err != nil {
		return
	}
	dir := filepath.Join(home, ".quartz")
	_ = os.MkdirAll(dir, 0o700)
	p := filepath.Join(dir, "config.json")
	m := map[string]any{}
	if raw, err := os.ReadFile(p); err == nil {
		_ = json.Unmarshal(raw, &m)
	}
	m["theme"] = theme
	if out, err := json.MarshalIndent(m, "", "  "); err == nil {
		_ = os.WriteFile(p, append(out, '\n'), 0o600)
	}
}

func listSessionPickerOptions(sessionsDir string) []tui.PickerOption {
	entries, err := os.ReadDir(sessionsDir)
	if err != nil {
		return nil
	}
	type item struct {
		id    string
		mtime time.Time
	}
	var items []item
	for _, e := range entries {
		if e.IsDir() || !strings.HasSuffix(e.Name(), ".jsonl") {
			continue
		}
		info, err := e.Info()
		if err != nil {
			continue
		}
		items = append(items, item{
			id:    strings.TrimSuffix(e.Name(), ".jsonl"),
			mtime: info.ModTime(),
		})
	}
	sort.Slice(items, func(i, j int) bool { return items[i].mtime.After(items[j].mtime) })
	if len(items) > 30 {
		items = items[:30]
	}
	opts := make([]tui.PickerOption, 0, len(items))
	for _, it := range items {
		label := it.id
		detail := it.mtime.Format("2006-01-02 15:04")
		if sess, _, err := core.LoadSession(it.id, sessionsDir); err == nil && sess != nil {
			if sess.Name != "" {
				detail = sess.Name + " · " + detail
			} else if sess.Model != "" {
				detail = sess.Model + " · " + detail
			}
		}
		opts = append(opts, tui.PickerOption{ID: it.id, Label: label, Detail: detail})
	}
	return opts
}

func runInteractiveTUI(args []string) int {
	fs := flag.NewFlagSet("quartz", flag.ContinueOnError)
	fs.SetOutput(os.Stderr)
	fs.Usage = usage
	var resumeID, providerName, modelName, effort, cwd string
	var cont, fork, verbose, noMeter bool
	var progressEvery int
	fs.StringVar(&resumeID, "r", "", "Resume a specific session by ID or name")
	fs.StringVar(&resumeID, "resume", "", "Resume a specific session by ID or name")
	fs.BoolVar(&cont, "c", false, "Resume the most recent session")
	fs.BoolVar(&cont, "continue", false, "Resume the most recent session")
	fs.BoolVar(&fork, "fork", false, "Fork the resumed session into a new session ID")
	fs.StringVar(&providerName, "provider", "", "LLM provider override")
	fs.StringVar(&modelName, "model", "", "Model override")
	fs.StringVar(&effort, "effort", "", "Reasoning effort override")
	fs.StringVar(&cwd, "cwd", "", "Working directory")
	fs.BoolVar(&verbose, "verbose", false, "Always show full code and output panels")
	fs.BoolVar(&noMeter, "no-meter", false, "Disable the per-turn status meter")
	fs.IntVar(&progressEvery, "progress-every", -1, "Ask the model to update every N tool calls")
	if err := fs.Parse(args); err != nil {
		if err == flag.ErrHelp {
			return 0
		}
		return 2
	}
	if fork && strings.TrimSpace(resumeID) == "" && !cont {
		fmt.Fprintln(os.Stderr, "Error: --fork requires -r/--resume <id> or -c/--continue")
		return 2
	}
	if cwd == "" {
		cwd, _ = os.Getwd()
	}
	homeDir, _ := os.UserHomeDir()

	settings, err := auth.LoadSettings("")
	if err != nil {
		settings = auth.DefaultSettings()
	}
	store := auth.NewStore("")
	reg := providers.NewRegistry(settings, store)

	resolveProv := func(pName, mName string) (providers.Provider, string, int, error) {
		p, m, err := reg.Resolve(pName, mName)
		if err != nil {
			return nil, "", 0, err
		}
		return p, m, reg.ResolveContextTokens(pName, m), nil
	}

	prov, activeModel, ctxTokens, err := resolveProv(providerName, modelName)
	if err != nil {
		fmt.Fprintf(os.Stderr, "Error resolving provider: %v\n", err)
		return 1
	}
	activeProvider := providerName
	if activeProvider == "" {
		activeProvider = settings.DefaultProvider
	}
	activeEffort := reg.ResolveEffort(activeProvider, effort)

	sessionsDir, _ := core.DefaultSessionsDir()
	var sess *core.Session
	var msgs []core.Message
	var initialReplay []core.Message
	if strings.TrimSpace(resumeID) != "" {
		loaded, loadedMsgs, err := core.ResolveSession(resumeID, cwd, sessionsDir)
		if err != nil {
			fmt.Fprintf(os.Stderr, "Error loading session %s: %v\n", resumeID, err)
			return 1
		}
		if fork {
			loaded, loadedMsgs, err = core.ForkSession(loaded, loadedMsgs, cwd, sessionsDir)
			if err != nil {
				fmt.Fprintf(os.Stderr, "Error forking session %s: %v\n", resumeID, err)
				return 1
			}
		}
		sess = loaded
		msgs = loadedMsgs
		initialReplay = append([]core.Message(nil), msgs...)
	} else if cont {
		loaded, loadedMsgs, err := core.LatestSession(cwd, sessionsDir)
		if err != nil {
			fmt.Fprintf(os.Stderr, "Error: %v. Start a new session with `quartz`.\n", err)
			return 1
		}
		if fork {
			loaded, loadedMsgs, err = core.ForkSession(loaded, loadedMsgs, cwd, sessionsDir)
			if err != nil {
				fmt.Fprintf(os.Stderr, "Error forking latest session: %v\n", err)
				return 1
			}
		}
		sess = loaded
		msgs = loadedMsgs
		initialReplay = append([]core.Message(nil), msgs...)
	}
	_ = noMeter
	_ = progressEvery

	var mcpCfgs map[string]mcp.ServerConfig
	var mcpPool *mcp.Pool
	if cfgs, err := mcp.LoadConfig(homeDir, cwd); err == nil {
		mcpCfgs = cfgs
		if len(cfgs) > 0 {
			mcpPool = mcp.NewPool(cfgs)
			defer mcpPool.Close()
		}
	}

	var stateMu sync.Mutex
	var pendingAttachments []string
	defer func() {
		stateMu.Lock()
		if sess != nil {
			sess.Unlock()
		}
		stateMu.Unlock()
	}()
	if sess != nil {
		_ = sess.Lock()
		for len(msgs) > 0 && msgs[0].Role == core.RoleSystem {
			msgs = msgs[1:]
		}
	}

	sessionScratchDir := func(s *core.Session) string {
		sid := "scratch"
		if s != nil && s.ID != "" {
			sid = s.ID
		}
		dir := filepath.Join(homeDir, ".quartz", "scratch", sid)
		_ = os.MkdirAll(dir, 0o700)
		return dir
	}

	ensureSession := func() (*core.Session, error) {
		if sess != nil {
			return sess, nil
		}
		created, err := core.CreateSession(cwd, sessionsDir)
		if err != nil {
			return nil, err
		}
		_ = created.Lock()
		sess = created
		return sess, nil
	}

	activeAgentsProfile := settings.AgentsProfile
	if strings.TrimSpace(activeAgentsProfile) == "" {
		activeAgentsProfile = "default"
	}
	buildTUISystemPrompt := func() string {
		stateMu.Lock()
		curS := sess
		stateMu.Unlock()
		return core.BuildSystemPrompt(core.PromptOptions{
			Cwd:           cwd,
			ScratchDir:    sessionScratchDir(curS),
			Channel:       "tui",
			HomeDir:       homeDir,
			AgentsProfile: activeAgentsProfile,
			NoMeter:       noMeter,
		})
	}

	runner := kernel.NewRunner(kernel.RunnerConfig{})
	bgMgr := background.NewManager()
	defer bgMgr.Close()

	lastPromptTokens := 0
	var sctx *cli.SlashContext
	sctx = &cli.SlashContext{
		Session:      sess,
		Messages:     msgs,
		Provider:     activeProvider,
		Model:        activeModel,
		Effort:       activeEffort,
		Cwd:          cwd,
		SessionsDir:  sessionsDir,
		Verbose:      &verbose,
		LLM:          providerAdapter{p: prov},
		SystemPrompt: buildTUISystemPrompt,
		OnModelChange: func(newProv, newModel string) {
			if p, m, ct, err := resolveProv(newProv, newModel); err == nil {
				prov = p
				activeModel = m
				ctxTokens = ct
				if newProv != "" {
					activeProvider = newProv
				}
				sctx.LLM = providerAdapter{p: prov}
			}
		},
		OnReset: func() {
			stateMu.Lock()
			if sess != nil {
				sess.Unlock()
				sess = nil
			}
			msgs = nil
			lastPromptTokens = 0
			pendingAttachments = nil
			stateMu.Unlock()
			sctx.Session = nil
			sctx.Messages = nil
		},
		OnAttach: func(path string) {
			stateMu.Lock()
			pendingAttachments = append(pendingAttachments, path)
			stateMu.Unlock()
		},
	}

	configPath := filepath.Join(homeDir, ".quartz", "config.json")
	loadSettingsVals := func() tui.SettingsValues {
		s, err := auth.LoadSettings("")
		if err != nil {
			s = auth.DefaultSettings()
		}
		profile := s.AgentsProfile
		if strings.TrimSpace(profile) == "" {
			profile = activeAgentsProfile
		}
		return tui.SettingsValues{
			Theme:                loadConfiguredTheme(),
			AgentsProfile:        profile,
			AgentsProfiles:       core.ListGlobalAgentsProfiles(homeDir),
			Notifications:        s.Notifications,
			CompactReserveTokens: s.CompactReserveTokens,
			KeepRecentTokens:     s.KeepRecentTokens,
			ProgressEvery:        s.ProgressEvery,
			DefaultProvider:      activeProvider,
			DefaultModel:         activeModel,
			DefaultEffort:        activeEffort,
		}
	}
	saveSettingsVals := func(vals tui.SettingsValues) error {
		_ = os.MkdirAll(filepath.Dir(configPath), 0o700)
		m := map[string]any{}
		if raw, err := os.ReadFile(configPath); err == nil {
			_ = json.Unmarshal(raw, &m)
		}
		m["theme"] = vals.Theme
		m["agents_profile"] = vals.AgentsProfile
		m["notifications"] = vals.Notifications
		m["compact_reserve_tokens"] = vals.CompactReserveTokens
		m["keep_recent_tokens"] = vals.KeepRecentTokens
		m["progress_every"] = vals.ProgressEvery
		out, err := json.MarshalIndent(m, "", "  ")
		if err != nil {
			return err
		}
		if err := os.WriteFile(configPath, append(out, '\n'), 0o600); err != nil {
			return err
		}
		if vals.AgentsProfile != activeAgentsProfile {
			activeAgentsProfile = vals.AgentsProfile
			newSys := core.TextMessage(core.RoleSystem, buildTUISystemPrompt())
			if len(msgs) > 0 && msgs[0].Role == core.RoleSystem {
				msgs[0] = newSys
			} else {
				msgs = append([]core.Message{newSys}, msgs...)
			}
			sctx.Messages = msgs
		}
		return nil
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM)
	defer stop()

	err = tui.Run(ctx, tui.AppConfig{
		Version:     version,
		Cwd:         cwd,
		HomeDir:     homeDir,
		Theme:       loadConfiguredTheme(),
		ModelLabel:  func() string { return sctx.Model },
		EffortLabel: func() string { return sctx.Effort },
		SessionID: func() string {
			if sess == nil {
				return ""
			}
			return sess.ID
		},
		UsageInfo:       func() (int, int) { return lastPromptTokens, ctxTokens },
		InitialMessages: initialReplay,
		LoadSettings:    loadSettingsVals,
		SaveSettings:    saveSettingsVals,
		ConfiguredProviders: func() map[string]bool {
			out := map[string]bool{}
			if listed, err := store.List(); err == nil {
				for k := range listed {
					out[k] = true
				}
			}
			return out
		},
		SaveAuth: func(provider, apiKey, baseURL string) error {
			return store.Set(provider, auth.Credentials{
				APIKey:  apiKey,
				BaseURL: baseURL,
			})
		},
		DeleteAuth: func(provider string) (bool, error) {
			return store.Delete(provider)
		},
		MCPServers: func() []tui.MCPServerStatus {
			names := make([]string, 0, len(mcpCfgs))
			for name := range mcpCfgs {
				names = append(names, name)
			}
			sort.Strings(names)
			out := make([]tui.MCPServerStatus, 0, len(names))
			for _, name := range names {
				cfg := mcpCfgs[name]
				detail := cfg.URL
				if detail == "" {
					detail = strings.TrimSpace(cfg.Command + " " + strings.Join(cfg.Args, " "))
				}
				out = append(out, tui.MCPServerStatus{
					Name:      name,
					Transport: cfg.Transport,
					Enabled:   !cfg.Disabled,
					Detail:    detail,
				})
			}
			return out
		},
		Providers: func() []tui.ProviderOption {
			order := []string{"openrouter", "opencode-go", "openai", "deepseek", "custom"}
			out := make([]tui.ProviderOption, 0, len(order))
			for _, id := range order {
				label := id
				if spec, ok := reg.Spec(id); ok && strings.TrimSpace(spec.Label) != "" {
					label = spec.Label
				}
				apiKey, _, _ := store.ResolveAPIKey(id)
				out = append(out, tui.ProviderOption{
					ID:         id,
					Label:      label,
					Configured: strings.TrimSpace(apiKey) != "",
					AuthLabel:  "api key",
				})
			}
			return out
		},
		DiscoverModels: func(ctx context.Context, providerID string) ([]string, []string, error) {
			spec, _ := reg.Spec(providerID)
			var efforts []string
			if providerID == "opencode-go" {
				efforts = []string{"minimal", "low", "medium", "high", "xhigh", "max"}
			} else if len(spec.Efforts) > 0 {
				efforts = append([]string(nil), spec.Efforts...)
			}

			dedupSort := func(in []string) []string {
				seen := make(map[string]struct{}, len(in))
				out := make([]string, 0, len(in))
				for _, m := range in {
					m = strings.TrimSpace(m)
					if m == "" {
						continue
					}
					if _, ok := seen[m]; ok {
						continue
					}
					seen[m] = struct{}{}
					out = append(out, m)
				}
				sort.Strings(out)
				return out
			}

			var discErr error
			if client, _, err := reg.Resolve(providerID, spec.DefaultModel); err == nil {
				dctx, cancel := context.WithTimeout(ctx, 5*time.Second)
				listed, listErr := client.ListModels(dctx)
				cancel()
				if listErr == nil && len(listed) > 0 {
					return dedupSort(listed), efforts, nil
				}
				discErr = listErr
			} else {
				discErr = err
			}

			fallback := append([]string(nil), spec.Models...)
			if spec.DefaultModel != "" {
				fallback = append(fallback, spec.DefaultModel)
			}
			if providerID == activeProvider && activeModel != "" {
				fallback = append(fallback, activeModel)
			}
			return dedupSort(fallback), efforts, discErr
		},
		OnModelEffortSelect: func(providerID, modelID, newEffort string, saveAsDefault bool) error {
			p, m, ct, err := resolveProv(providerID, modelID)
			if err != nil {
				return err
			}
			prov = p
			activeProvider = providerID
			activeModel = m
			ctxTokens = ct
			if strings.TrimSpace(newEffort) != "" {
				activeEffort = strings.TrimSpace(newEffort)
			}
			sctx.Provider = activeProvider
			sctx.Model = activeModel
			sctx.Effort = activeEffort
			sctx.LLM = providerAdapter{p: prov}

			if saveAsDefault {
				_ = os.MkdirAll(filepath.Dir(configPath), 0o700)
				cfgMap := map[string]any{}
				if raw, err := os.ReadFile(configPath); err == nil {
					_ = json.Unmarshal(raw, &cfgMap)
				}
				cfgMap["provider"] = activeProvider
				cfgMap["model"] = activeModel
				cfgMap["effort"] = activeEffort
				out, err := json.MarshalIndent(cfgMap, "", "  ")
				if err != nil {
					return err
				}
				if err := os.WriteFile(configPath, append(out, '\n'), 0o600); err != nil {
					return err
				}
			}
			return nil
		},
		Models: func() []string {
			var out []string
			seen := map[string]bool{}
			add := func(s string) {
				if s != "" && !seen[s] {
					seen[s] = true
					out = append(out, s)
				}
			}
			add(sctx.Provider + "/" + sctx.Model)
			for _, spec := range reg.ListProviders() {
				if spec.DefaultModel != "" {
					add(spec.Name + "/" + spec.DefaultModel)
				}
				for _, m := range spec.Models {
					add(spec.Name + "/" + m)
				}
			}
			return out
		},
		Sessions: func() []tui.PickerOption {
			return listSessionPickerOptions(sessionsDir)
		},
		OnSelectSession: func(id string) error {
			loaded, loadedMsgs, err := core.LoadSession(id, sessionsDir)
			if err != nil {
				return err
			}
			for len(loadedMsgs) > 0 && loadedMsgs[0].Role == core.RoleSystem {
				loadedMsgs = loadedMsgs[1:]
			}
			stateMu.Lock()
			if sess != nil {
				sess.Unlock()
			}
			_ = loaded.Lock()
			sess = loaded
			msgs = loadedMsgs
			sctx.Session = sess
			sctx.Messages = msgs
			stateMu.Unlock()
			return nil
		},
		OnThemeChange: saveConfiguredTheme,
		BgManager:     bgMgr,
		HandleSlash: func(line string) (bool, string, bool) {
			stateMu.Lock()
			sctx.Session = sess
			sctx.Messages = msgs
			stateMu.Unlock()
			handled, out, exit := cli.HandleSlashCommand(line, sctx)
			stateMu.Lock()
			sess = sctx.Session
			msgs = sctx.Messages
			stateMu.Unlock()
			return handled, out, exit
		},
		RunTurn: func(turnCtx context.Context, input string, obs *core.TurnObserver) (string, error) {
			stateMu.Lock()
			curSess, err := ensureSession()
			if err != nil {
				stateMu.Unlock()
				return "", err
			}
			sctx.Session = curSess
			turnMsgs := append([]core.Message(nil), msgs...)
			atts := append([]string(nil), pendingAttachments...)
			pendingAttachments = nil
			stateMu.Unlock()

			userPrompt := input
			if len(atts) > 0 {
				userPrompt += "\n\n[Attached files: " + strings.Join(atts, ", ") + "]"
			}
			turnMsgs = append(turnMsgs, core.TextMessage(core.RoleUser, userPrompt))
			scratchDir := sessionScratchDir(curSess)

			var noticeMu sync.Mutex
			var pendingNotices []string
			pushNotice := func(msg string) {
				if strings.TrimSpace(msg) == "" {
					return
				}
				noticeMu.Lock()
				pendingNotices = append(pendingNotices, msg)
				noticeMu.Unlock()
			}
			drainNotices := func() []string {
				noticeMu.Lock()
				defer noticeMu.Unlock()
				if len(pendingNotices) == 0 {
					return nil
				}
				out := pendingNotices
				pendingNotices = nil
				return out
			}
			bgMgr.OnComplete = func(j *background.Job) {
				if j != nil {
					pushNotice(j.FormatNotice())
				}
			}
			cronMgr := background.NewCronManager(func(ev background.CronEvent) {
				pushNotice(ev.FormatNotice())
			})
			defer cronMgr.Close()

			_, pyErr := exec.LookPath("python3")
			codeMode := pyErr == nil
			turnRunner := runner
			if codeMode {
				if bridge, bErr := kernel.NewBridge(kernel.BridgeConfig{
					CWD:        cwd,
					Runner:     runner,
					Background: bgMgr,
					Cron:       cronMgr,
					MCP:        mcpPool,
				}); bErr == nil {
					defer bridge.Close()
					turnRunner = kernel.NewRunner(kernel.RunnerConfig{
						CWD:        cwd,
						ScratchDir: scratchDir,
						SessionID:  curSess.ID,
						BridgeSock: bridge.SocketPath(),
					})
				}
			}

			ka := &kernelAdapter{
				r:          turnRunner,
				cwd:        cwd,
				scratchDir: scratchDir,
				sessionID:  curSess.ID,
			}
			var (
				toolReg      core.ToolRegistry
				toolDefs     []core.ToolDef
				extraHandler func(ctx context.Context, name, rawArgs string) (core.CellResult, bool, error)
			)
			if codeMode {
				toolDefs = core.CodeModeTools()
			} else {
				reg := tools.DefaultRegistry(tools.Options{
					Cwd:        cwd,
					ScratchDir: scratchDir,
					Kernel:     turnRunner,
					Background: bgMgr,
				})
				toolReg = reg
				toolDefs = reg.Defs()
				if mcpPool != nil {
					listCtx, cancel := context.WithTimeout(turnCtx, 10*time.Second)
					mcpTools, _ := mcpPool.ListAllTools(listCtx)
					cancel()
					if len(mcpTools) > 0 {
						mcpRoute := make(map[string]mcp.ToolSpec, len(mcpTools))
						for _, t := range mcpTools {
							alias := mcpToolName(t.Server, t.Name)
							mcpRoute[alias] = t
							params := t.InputSchema
							if params == nil {
								params = map[string]any{"type": "object", "properties": map[string]any{}}
							}
							toolDefs = append(toolDefs, core.ToolDef{
								Type: "function",
								Function: core.ToolFunctionDef{
									Name:        alias,
									Description: fmt.Sprintf("[MCP %s] %s", t.Server, t.Description),
									Parameters:  params,
								},
							})
						}
						extraHandler = func(tctx context.Context, name, rawArgs string) (core.CellResult, bool, error) {
							spec, ok := mcpRoute[name]
							if !ok {
								return core.CellResult{}, false, nil
							}
							var args map[string]any
							if strings.TrimSpace(rawArgs) != "" {
								if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
									return core.CellResult{OK: false, Stderr: "invalid JSON args: " + err.Error()}, true, nil
								}
							}
							res, err := mcpPool.CallTool(tctx, spec.Server, spec.Name, args)
							if err != nil {
								return core.CellResult{OK: false, Stderr: err.Error()}, true, nil
							}
							if res.IsError {
								return core.CellResult{OK: false, Stderr: res.Text}, true, nil
							}
							return core.CellResult{OK: true, Stdout: res.Text}, true, nil
						}
					}
				}
			}

			curSettings, sErr := auth.LoadSettings("")
			if sErr != nil {
				curSettings = settings
			}
			sysPrompt := buildTUISystemPrompt()
			res, err := core.AgentLoop(turnCtx, providerAdapter{p: prov}, ka, turnMsgs, core.LoopConfig{
				Model:                sctx.Model,
				SystemPrompt:         sysPrompt,
				Tools:                toolDefs,
				ToolRegistry:         toolReg,
				Effort:               sctx.Effort,
				MaxContextTokens:     ctxTokens,
				CompactReserveTokens: curSettings.CompactReserveTokens,
				KeepRecentTokens:     curSettings.KeepRecentTokens,
				Stream:               true,
				Observer:             obs,
				ExtraToolHandler:     extraHandler,
				DrainNotices:         drainNotices,
			})
			if len(res.Messages) > 0 {
				stateMu.Lock()
				msgs = res.Messages
				lastPromptTokens = res.LastPromptTokens
				sctx.Messages = msgs
				sctx.LastUsage = res.Usage
				stateMu.Unlock()
				_ = curSess.SaveMessages(res.Messages, res.Compacted)
			}
			if err != nil {
				return "", err
			}
			return strings.TrimSpace(res.Text), nil
		},
	})
	if err != nil {
		fmt.Fprintf(os.Stderr, "TUI error: %v\n", err)
		return 1
	}
	return 0
}
