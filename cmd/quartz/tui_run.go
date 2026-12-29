package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
	"time"

	"github.com/danielwijaya93/quartz/internal/auth"
	"github.com/danielwijaya93/quartz/internal/background"
	"github.com/danielwijaya93/quartz/internal/cli"
	"github.com/danielwijaya93/quartz/internal/core"
	"github.com/danielwijaya93/quartz/internal/kernel"
	"github.com/danielwijaya93/quartz/internal/mcp"
	"github.com/danielwijaya93/quartz/internal/providers"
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
	p := filepath.Join(home, ".quartz", "config.json")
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
	var resumeID, providerName, modelName, effort, cwd string
	fs.StringVar(&resumeID, "resume", "", "Resume an existing session ID")
	fs.StringVar(&providerName, "provider", "", "LLM provider override")
	fs.StringVar(&modelName, "model", "", "Model override")
	fs.StringVar(&effort, "effort", "", "Reasoning effort override")
	fs.StringVar(&cwd, "cwd", "", "Working directory")
	if err := fs.Parse(args); err != nil {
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
	sess, msgs, err := loadOrCreateSession(resumeID, cwd, sessionsDir)
	if err != nil {
		fmt.Fprintf(os.Stderr, "Error initializing session: %v\n", err)
		return 1
	}
	initialReplay := append([]core.Message(nil), msgs...)

	var mcpPool *mcp.Pool
	if mcpCfgs, err := mcp.LoadConfig(homeDir, cwd); err == nil && len(mcpCfgs) > 0 {
		mcpPool = mcp.NewPool(mcpCfgs)
		defer mcpPool.Close()
	}

	if len(msgs) == 0 {
		sysPrompt := core.BuildSystemPrompt(core.PromptOptions{
			Cwd:        cwd,
			ScratchDir: cwd,
			Channel:    "tui",
			HomeDir:    homeDir,
		})
		msgs = append(msgs, core.TextMessage(core.RoleSystem, sysPrompt))
	}

	runner := kernel.NewRunner(kernel.RunnerConfig{})
	bgMgr := background.NewManager()
	defer bgMgr.Close()

	lastPromptTokens := 0
	sctx := &cli.SlashContext{
		Session:     sess,
		Messages:    msgs,
		Provider:    activeProvider,
		Model:       activeModel,
		Effort:      activeEffort,
		Cwd:         cwd,
		SessionsDir: sessionsDir,
		LLM:         providerAdapter{p: prov},
		OnModelChange: func(newProv, newModel string) {
			if p, m, ct, err := resolveProv(newProv, newModel); err == nil {
				prov = p
				activeModel = m
				ctxTokens = ct
				if newProv != "" {
					activeProvider = newProv
				}
			}
		},
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM)
	defer stop()

	err = tui.Run(ctx, tui.AppConfig{
		Version:         version,
		Cwd:             cwd,
		Theme:           loadConfiguredTheme(),
		ModelLabel:      func() string { return sctx.Model },
		EffortLabel:     func() string { return sctx.Effort },
		SessionID:       func() string { return sess.ID },
		UsageInfo:       func() (int, int) { return lastPromptTokens, ctxTokens },
		InitialMessages: initialReplay,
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
			sess = loaded
			msgs = loadedMsgs
			sctx.Session = sess
			sctx.Messages = msgs
			return nil
		},
		OnThemeChange: saveConfiguredTheme,
		BgManager:     bgMgr,
		HandleSlash: func(line string) (bool, string, bool) {
			sctx.Messages = msgs
			handled, out, exit := cli.HandleSlashCommand(line, sctx)
			msgs = sctx.Messages
			return handled, out, exit
		},
		RunTurn: func(turnCtx context.Context, input string, obs *core.TurnObserver) (string, error) {
			msgs = append(msgs, core.TextMessage(core.RoleUser, input))
			ka := &kernelAdapter{
				r:          runner,
				cwd:        cwd,
				scratchDir: cwd,
				sessionID:  sess.ID,
			}
			tools := core.DefaultTools()
			var extraHandler func(ctx context.Context, name, rawArgs string) (core.CellResult, bool, error)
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
						tools = append(tools, core.ToolDef{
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

			res, err := core.AgentLoop(turnCtx, providerAdapter{p: prov}, ka, msgs, core.LoopConfig{
				Model:            sctx.Model,
				Tools:            tools,
				Effort:           sctx.Effort,
				MaxContextTokens: ctxTokens,
				Stream:           true,
				Observer:         obs,
				ExtraToolHandler: extraHandler,
			})
			if err != nil {
				return "", err
			}
			msgs = res.Messages
			lastPromptTokens = res.LastPromptTokens
			sctx.LastUsage = res.Usage
			_ = sess.SaveMessages(msgs, false)
			return strings.TrimSpace(res.Text), nil
		},
	})
	if err != nil {
		fmt.Fprintf(os.Stderr, "TUI error: %v\n", err)
		return 1
	}
	return 0
}
