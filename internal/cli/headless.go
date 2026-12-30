package cli

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"mime"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strings"
	"sync"
	"syscall"

	"github.com/danielwijaya93/quartz/internal/acp"
	"github.com/danielwijaya93/quartz/internal/auth"
	"github.com/danielwijaya93/quartz/internal/background"
	"github.com/danielwijaya93/quartz/internal/core"
	"github.com/danielwijaya93/quartz/internal/kernel"
	"github.com/danielwijaya93/quartz/internal/mcp"
	"github.com/danielwijaya93/quartz/internal/providers"
	"github.com/danielwijaya93/quartz/internal/storage"
	"github.com/danielwijaya93/quartz/internal/tools"
)

// HeadlessJSONOutput is emitted to stdout when --json is passed to RunHeadless.
type HeadlessJSONOutput struct {
	SessionID string     `json:"session_id"`
	Text      string     `json:"text"`
	Usage     core.Usage `json:"usage"`
}

// headlessDeps allows tests to inject mock providers, executors, and paths.
type headlessDeps struct {
	provider     core.LLMProvider
	exec         core.CellExecutor
	acpRunner    core.ACPRunner
	mcpPool      *mcp.Pool
	sessionsDir  string
	settingsPath string
	authPath     string
	homeDir      string
}

type stringSliceFlag []string

func (s *stringSliceFlag) String() string { return strings.Join(*s, ",") }
func (s *stringSliceFlag) Set(v string) error {
	*s = append(*s, v)
	return nil
}

type headlessFlags struct {
	prompt        string
	resume        string
	cont          bool
	fork          bool
	images        stringSliceFlag
	provider      string
	model         string
	effort        string
	cwd           string
	jsonOut       bool
	useACP        bool
	verbose       bool
	noMeter       bool
	progressEvery int
	maxTurns      int
}

// RunHeadless runs a single headless prompt turn (`quartz -p "<prompt>"`),
// streaming assistant text deltas to stdout (or emitting JSON with --json),
// printing the session ID to stderr on new sessions, and persisting messages
// to ~/.quartz/sessions/<id>.jsonl.
func RunHeadless(args []string, stdout, stderr io.Writer, stdin io.Reader) int {
	return runHeadlessWith(args, stdout, stderr, stdin, headlessDeps{})
}

func parseHeadlessFlags(args []string, stderr io.Writer) (headlessFlags, error) {
	var f headlessFlags
	fs := flag.NewFlagSet("quartz", flag.ContinueOnError)
	fs.SetOutput(stderr)

	fs.StringVar(&f.prompt, "p", "", "Prompt text (use '-' to read from stdin)")
	fs.StringVar(&f.prompt, "prompt", "", "Prompt text (use '-' to read from stdin)")
	fs.StringVar(&f.resume, "r", "", "Resume an existing session by ID or name")
	fs.StringVar(&f.resume, "resume", "", "Resume an existing session by ID or name")
	fs.BoolVar(&f.cont, "c", false, "Resume the most recent session")
	fs.BoolVar(&f.cont, "continue", false, "Resume the most recent session")
	fs.BoolVar(&f.fork, "fork", false, "Fork the resumed session into a new session ID")
	fs.Var(&f.images, "image", "Attach an image file to the prompt (repeatable)")
	fs.Var(&f.images, "attach", "Attach an image file to the prompt (repeatable)")
	fs.StringVar(&f.provider, "provider", "", "LLM provider override")
	fs.StringVar(&f.model, "model", "", "Model ID override")
	fs.StringVar(&f.effort, "effort", "", "Reasoning effort override (low|medium|high|xhigh|max)")
	fs.StringVar(&f.cwd, "cwd", "", "Working directory override")
	fs.BoolVar(&f.jsonOut, "json", false, "Output JSON {session_id, text, usage}")
	fs.BoolVar(&f.useACP, "acp", false, "Route turn through ACP agent manager")
	fs.BoolVar(&f.verbose, "verbose", false, "Show verbose output")
	fs.BoolVar(&f.noMeter, "no-meter", false, "Disable the per-turn status meter")
	fs.IntVar(&f.progressEvery, "progress-every", -1, "Ask model to update every N calls")
	fs.IntVar(&f.maxTurns, "max-turns", 0, "Maximum number of LLM turns")

	if err := fs.Parse(args); err != nil {
		return f, err
	}
	if f.prompt == "" && fs.NArg() > 0 {
		f.prompt = strings.Join(fs.Args(), " ")
	}
	return f, nil
}

func isCharDevice(r io.Reader) bool {
	f, ok := r.(*os.File)
	if !ok {
		return false
	}
	info, err := f.Stat()
	if err != nil {
		return false
	}
	return info.Mode()&os.ModeCharDevice != 0
}

func resolvePrompt(flagPrompt string, stdin io.Reader) (string, error) {
	prompt := flagPrompt
	if prompt == "-" || (prompt == "" && stdin != nil && !isCharDevice(stdin)) {
		data, err := io.ReadAll(stdin)
		if err != nil {
			return "", fmt.Errorf("read stdin: %w", err)
		}
		prompt = string(data)
	}
	prompt = strings.TrimSpace(prompt)
	if prompt == "" {
		return "", errors.New("prompt is required (pass -p \"<prompt>\" or pipe stdin)")
	}
	return prompt, nil
}

func runHeadlessWith(args []string, stdout, stderr io.Writer, stdin io.Reader, deps headlessDeps) int {
	if stdout == nil {
		stdout = os.Stdout
	}
	if stderr == nil {
		stderr = os.Stderr
	}

	flags, err := parseHeadlessFlags(args, stderr)
	if err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return 0
		}
		return 2
	}

	prompt, err := resolvePrompt(flags.prompt, stdin)
	if err != nil {
		fmt.Fprintf(stderr, "Error: %v\n", err)
		return 2
	}

	cwd := strings.TrimSpace(flags.cwd)
	if cwd == "" {
		cwd, err = os.Getwd()
		if err != nil {
			fmt.Fprintf(stderr, "Error: resolve cwd: %v\n", err)
			return 1
		}
	} else {
		cwd, err = filepath.Abs(cwd)
		if err != nil {
			fmt.Fprintf(stderr, "Error: resolve cwd: %v\n", err)
			return 1
		}
	}

	settings, err := auth.LoadSettings(deps.settingsPath)
	if err != nil {
		fmt.Fprintf(stderr, "Error: %v\n", err)
		return 1
	}

	sessionsDir := strings.TrimSpace(deps.sessionsDir)
	if sessionsDir == "" {
		sessionsDir, err = core.DefaultSessionsDir()
		if err != nil {
			fmt.Fprintf(stderr, "Error: %v\n", err)
			return 1
		}
	}

	if flags.fork && strings.TrimSpace(flags.resume) == "" && !flags.cont {
		fmt.Fprintln(stderr, "Error: --fork requires -r/--resume <id> or -c/--continue")
		return 2
	}

	var (
		session   *core.Session
		messages  []core.Message
		isResumed bool
	)
	if resumeID := strings.TrimSpace(flags.resume); resumeID != "" {
		session, messages, err = core.ResolveSession(resumeID, cwd, sessionsDir)
		if err != nil {
			fmt.Fprintf(stderr, "Error: resume session %q: %v\n", resumeID, err)
			return 1
		}
		if flags.fork {
			session, messages, err = core.ForkSession(session, messages, cwd, sessionsDir)
			if err != nil {
				fmt.Fprintf(stderr, "Error: fork session %q: %v\n", resumeID, err)
				return 1
			}
			fmt.Fprintf(stderr, "session: %s\n", session.ID)
		}
		isResumed = true
		if flags.cwd == "" && session.Cwd != "" {
			cwd = session.Cwd
		}
	} else if flags.cont {
		session, messages, err = core.LatestSession(cwd, sessionsDir)
		if err != nil {
			fmt.Fprintf(stderr, "Error: continue session: %v\n", err)
			return 1
		}
		if flags.fork {
			session, messages, err = core.ForkSession(session, messages, cwd, sessionsDir)
			if err != nil {
				fmt.Fprintf(stderr, "Error: fork latest session: %v\n", err)
				return 1
			}
			fmt.Fprintf(stderr, "session: %s\n", session.ID)
		}
		isResumed = true
		if flags.cwd == "" && session.Cwd != "" {
			cwd = session.Cwd
		}
	} else {
		session, err = core.CreateSession(cwd, sessionsDir, core.WithOrigin(core.OriginCLI))
		if err != nil {
			fmt.Fprintf(stderr, "Error: create session: %v\n", err)
			return 1
		}
		fmt.Fprintf(stderr, "session: %s\n", session.ID)
	}

	if err := session.Lock(); err != nil {
		fmt.Fprintf(stderr, "Error: %v\n", err)
		return 1
	}
	defer session.Unlock()

	// Re-read messages after acquiring the lock so resumed turns never see stale state.
	if isResumed && !flags.fork {
		if reloaded, reloadedMsgs, loadErr := core.LoadSession(session.ID, sessionsDir); loadErr == nil {
			session = reloaded
			messages = reloadedMsgs
		}
	}
	// Never carry persisted leading RoleSystem messages into the live loop;
	// a fresh system prompt is passed via LoopConfig.SystemPrompt.
	for len(messages) > 0 && messages[0].Role == core.RoleSystem {
		messages = messages[1:]
	}

	homeDir := strings.TrimSpace(deps.homeDir)
	if homeDir == "" {
		homeDir, _ = os.UserHomeDir()
	}
	scratchDir := ""
	if homeDir != "" {
		scratchDir = filepath.Join(homeDir, ".quartz", "scratch", session.ID)
	}

	providerName := firstNonEmpty(flags.provider, session.Provider, settings.DefaultProvider)
	modelName := firstNonEmpty(flags.model, session.Model, settings.DefaultModel)
	effort := firstNonEmpty(flags.effort, session.Effort, settings.DefaultEffort)
	if effort != "" && !isValidEffort(effort) {
		fmt.Fprintf(stderr, "Error: invalid effort %q (expected low, medium, high, xhigh, or max)\n", effort)
		return 2
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	userMsg, err := buildHeadlessUserMessage(prompt, flags.images, cwd)
	if err != nil {
		fmt.Fprintf(stderr, "Error: %v\n", err)
		return 1
	}
	messages = append(messages, userMsg)

	var streamed strings.Builder
	endsWithNewline := true
	needTurnSep := false
	observer := &core.TurnObserver{
		OnTextDelta: func(delta string) {
			if delta == "" {
				return
			}
			if needTurnSep && streamed.Len() > 0 && !endsWithNewline {
				streamed.WriteByte('\n')
				if !flags.jsonOut {
					_, _ = io.WriteString(stdout, "\n")
				}
				endsWithNewline = true
			}
			needTurnSep = false
			streamed.WriteString(delta)
			if !flags.jsonOut {
				_, _ = io.WriteString(stdout, delta)
				endsWithNewline = strings.HasSuffix(delta, "\n")
			}
		},
		OnToolCall: func(_, _ string) {
			if streamed.Len() > 0 {
				needTurnSep = true
			}
		},
	}

	if flags.useACP {
		if providerName != "" || modelName != "" || effort != "" {
			_ = session.SetModelConfig(providerName, modelName, effort)
		}
		runner := deps.acpRunner
		var mgr *acp.Manager
		if runner == nil {
			cfg := acp.LoadConfig("")
			if modelName != "" {
				cfg.Model = modelName
			}
			if effort != "" {
				cfg.ThoughtLevel = effort
			}
			mgr = acp.NewManager(cwd, &cfg)
			defer func() { _ = mgr.Close() }()
			runner = &acpAdapter{mgr: mgr}
		}
		acpCfg := core.ACPLoopConfig{
			Cwd:      cwd,
			Observer: observer,
		}
		reply, updatedMsgs, runErr := core.ACPLoop(ctx, runner, session, messages, acpCfg)
		messages = updatedMsgs
		if runErr != nil {
			if errors.Is(runErr, context.Canceled) {
				fmt.Fprintln(stderr, "Interrupted.")
				return 130
			}
			fmt.Fprintf(stderr, "Error: %v\n", runErr)
			return 1
		}
		finalText := reply
		if streamed.Len() > 0 {
			finalText = strings.TrimSpace(streamed.String())
		}
		if flags.jsonOut {
			return writeJSONOutput(stdout, stderr, HeadlessJSONOutput{
				SessionID: session.ID,
				Text:      finalText,
			})
		}
		if streamed.Len() == 0 && finalText != "" {
			fmt.Fprintln(stdout, finalText)
		} else if streamed.Len() > 0 && !endsWithNewline {
			fmt.Fprintln(stdout)
		}
		return 0
	}

	// Standard LLM agent loop mode.
	llm := deps.provider
	maxContextTokens := core.DefaultMaxContextTokens
	if llm == nil {
		store := auth.NewStore(deps.authPath)
		reg := providers.NewRegistry(settings, store)
		p, resolvedModel, resolveErr := reg.Resolve(providerName, modelName)
		if resolveErr != nil {
			fmt.Fprintf(stderr, "Error: %v\n", resolveErr)
			return 1
		}
		llm = &providerAdapter{provider: p}
		modelName = resolvedModel
		if providerName == "" {
			providerName = p.Name()
		}
		if effort == "" {
			effort = reg.ResolveEffort(providerName, "")
		}
		if ct := reg.ResolveContextTokens(providerName, modelName); ct > 0 {
			maxContextTokens = ct
		}
	} else if modelName == "" {
		modelName = "mock"
	}

	if providerName != "" || modelName != "" || effort != "" {
		_ = session.SetModelConfig(providerName, modelName, effort)
	}
	if !isResumed {
		// Persist initial meta before running the turn so interrupted sessions remain inspectable.
		_ = session.SaveMessages(messages, false)
	}

	exec := deps.exec
	var (
		toolReg      core.ToolRegistry
		toolDefs     []core.ToolDef
		drainNotices func() []string
		codeMode     bool
	)

	mcpPool := deps.mcpPool
	if mcpPool == nil && deps.provider == nil && homeDir != "" {
		if mcpCfgs, mcpErr := mcp.LoadConfig(homeDir, cwd); mcpErr == nil && len(mcpCfgs) > 0 {
			mcpPool = mcp.NewPool(mcpCfgs)
			defer func() { _ = mcpPool.Close() }()
		}
	}

	if exec == nil {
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
		drainNotices = func() []string {
			noticeMu.Lock()
			defer noticeMu.Unlock()
			if len(pendingNotices) == 0 {
				return nil
			}
			out := pendingNotices
			pendingNotices = nil
			return out
		}

		bgMgr := background.NewManager()
		bgMgr.OnComplete = func(j *background.Job) {
			if j != nil {
				pushNotice(j.FormatNotice())
			}
		}
		defer bgMgr.Close()

		cronMgr := background.NewCronManager(func(ev background.CronEvent) {
			pushNotice(ev.FormatNotice())
		})
		defer cronMgr.Close()

		pyBin := "python3"
		if len(settings.PythonBin) > 0 && strings.TrimSpace(settings.PythonBin[0]) != "" {
			pyBin = settings.PythonBin[0]
		}
		_, pyErr := execLookPath(pyBin)
		codeMode = pyErr == nil

		var bridgeSock string
		if codeMode {
			bridge, bErr := kernel.NewBridge(kernel.BridgeConfig{
				CWD:        cwd,
				Background: bgMgr,
				Cron:       cronMgr,
				MCP:        mcpPool,
			})
			if bErr == nil {
				bridgeSock = bridge.SocketPath()
				defer bridge.Close()
			}
		}

		runner := kernel.NewRunner(kernel.RunnerConfig{
			CWD:        cwd,
			ScratchDir: scratchDir,
			SessionID:  session.ID,
			PythonCmd:  settings.PythonBin,
			BridgeSock: bridgeSock,
		})
		exec = &kernelAdapter{runner: runner, cwd: cwd}
		if codeMode {
			toolDefs = core.CodeModeTools()
		} else {
			reg := tools.DefaultRegistry(tools.Options{
				Cwd:        cwd,
				ScratchDir: scratchDir,
				Kernel:     runner,
				Background: bgMgr,
			})
			toolReg = reg
			toolDefs = reg.Defs()
		}
	}

	var (
		extraToolHandler func(ctx context.Context, name, rawArgs string) (core.CellResult, bool, error)
		mcpSummary       string
	)
	if mcpPool != nil {
		if specs, listErr := mcpPool.ListAllTools(ctx); listErr == nil && len(specs) > 0 {
			if codeMode {
				mcpSummary = mcp.FormatToolsSummary(specs)
			} else {
				if len(toolDefs) == 0 {
					toolDefs = append([]core.ToolDef{}, core.DefaultTools()...)
				}
				toolMap := make(map[string]mcp.ToolSpec, len(specs))
				var summaryLines []string
				for _, sp := range specs {
					safeName := mcpToolName(sp.Server, sp.Name)
					toolMap[safeName] = sp
					params := sp.InputSchema
					if params == nil {
						params = map[string]any{"type": "object", "properties": map[string]any{}}
					}
					toolDefs = append(toolDefs, core.ToolDef{
						Type: "function",
						Function: core.ToolFunctionDef{
							Name:        safeName,
							Description: sp.Description,
							Parameters:  params,
						},
					})
					summaryLines = append(summaryLines, fmt.Sprintf("- `%s` (%s/%s): %s", safeName, sp.Server, sp.Name, sp.Description))
				}
				mcpSummary = strings.Join(summaryLines, "\n")
				extraToolHandler = func(ctx context.Context, name, rawArgs string) (core.CellResult, bool, error) {
					sp, ok := toolMap[name]
					if !ok {
						return core.CellResult{}, false, nil
					}
					var parsed map[string]any
					if strings.TrimSpace(rawArgs) != "" {
						if err := json.Unmarshal([]byte(rawArgs), &parsed); err != nil {
							return core.CellResult{OK: false, Stderr: "invalid JSON arguments: " + err.Error()}, true, nil
						}
					}
					callRes, err := mcpPool.CallTool(ctx, sp.Server, sp.Name, parsed)
					if err != nil {
						return core.CellResult{OK: false, Stderr: err.Error()}, true, nil
					}
					if callRes.IsError {
						return core.CellResult{OK: false, Stderr: callRes.Text}, true, nil
					}
					return core.CellResult{OK: true, Stdout: callRes.Text}, true, nil
				}
			}
		}
	}

	systemPrompt := core.BuildSystemPrompt(core.PromptOptions{
		Cwd:             cwd,
		ScratchDir:      scratchDir,
		Channel:         "headless",
		MCPToolsSummary: mcpSummary,
		HomeDir:         homeDir,
		AgentsProfile:   settings.AgentsProfile,
		NoMeter:         flags.noMeter,
	})

	maxTurns := flags.maxTurns
	if maxTurns <= 0 {
		maxTurns = core.DefaultMaxTurns
	}

	var onUsage func(core.Usage)
	if deps.provider == nil || strings.TrimSpace(os.Getenv("QUARTZ_DB_PATH")) != "" {
		if qdb, dbErr := storage.Open(""); dbErr == nil {
			defer func() { _ = qdb.Close() }()
			onUsage = func(u core.Usage) {
				_ = qdb.RecordUsage(ctx, storage.UsageRecord{
					SessionID:       session.ID,
					Provider:        providerName,
					Model:           modelName,
					InputTokens:     u.InputTokens,
					OutputTokens:    u.OutputTokens,
					CacheReadTokens: u.CachedTokens,
					CostUSD:         u.CostUSD,
				})
			}
		}
	}

	loopCfg := core.LoopConfig{
		Model:                modelName,
		SystemPrompt:         systemPrompt,
		Tools:                toolDefs,
		ToolRegistry:         toolReg,
		MaxTurns:             maxTurns,
		MaxContextTokens:     maxContextTokens,
		CompactReserveTokens: settings.CompactReserveTokens,
		KeepRecentTokens:     settings.KeepRecentTokens,
		Stream:               true,
		Effort:               effort,
		Observer:             observer,
		ExtraToolHandler:     extraToolHandler,
		OnUsage:              onUsage,
		DisableMeter:         flags.noMeter,
		DrainNotices:         drainNotices,
	}

	res, runErr := core.AgentLoop(ctx, llm, exec, messages, loopCfg)
	if len(res.Messages) > 0 {
		_ = session.SaveMessages(res.Messages, res.Compacted)
	}
	if res.Usage.InputTokens > 0 || res.Usage.OutputTokens > 0 || res.Usage.CachedTokens > 0 {
		_ = session.SaveUsage(map[string]int{
			"input_tokens":  res.Usage.InputTokens,
			"output_tokens": res.Usage.OutputTokens,
			"cached_tokens": res.Usage.CachedTokens,
		})
	}

	if runErr != nil {
		if errors.Is(runErr, context.Canceled) {
			fmt.Fprintln(stderr, "Interrupted.")
			return 130
		}
		fmt.Fprintf(stderr, "Error: %v\n", runErr)
		return 1
	}

	if flags.jsonOut {
		return writeJSONOutput(stdout, stderr, HeadlessJSONOutput{
			SessionID: session.ID,
			Text:      res.Text,
			Usage:     res.Usage,
		})
	}

	if streamed.Len() == 0 && res.Text != "" {
		fmt.Fprintln(stdout, res.Text)
	} else if streamed.Len() > 0 && !endsWithNewline {
		fmt.Fprintln(stdout)
	}
	return 0
}

func writeJSONOutput(stdout, stderr io.Writer, out HeadlessJSONOutput) int {
	enc := json.NewEncoder(stdout)
	if err := enc.Encode(out); err != nil {
		fmt.Fprintf(stderr, "Error: encode json: %v\n", err)
		return 1
	}
	return 0
}

func mcpToolName(server, tool string) string {
	clean := func(s string) string {
		var b strings.Builder
		for _, r := range s {
			if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') || r == '_' || r == '-' {
				b.WriteRune(r)
			} else {
				b.WriteByte('_')
			}
		}
		return b.String()
	}
	return "mcp__" + clean(server) + "__" + clean(tool)
}

var execLookPath = exec.LookPath

func firstNonEmpty(vals ...string) string {
	for _, v := range vals {
		if s := strings.TrimSpace(v); s != "" {
			return s
		}
	}
	return ""
}

func buildHeadlessUserMessage(prompt string, imagePaths []string, cwd string) (core.Message, error) {
	if len(imagePaths) == 0 {
		return core.TextMessage(core.RoleUser, prompt), nil
	}
	parts := []core.ContentPart{{Type: "text", Text: prompt}}
	for _, raw := range imagePaths {
		p := strings.TrimSpace(raw)
		if p == "" {
			continue
		}
		if strings.HasPrefix(p, "~/") {
			if home, err := os.UserHomeDir(); err == nil {
				p = filepath.Join(home, p[2:])
			}
		}
		if !filepath.IsAbs(p) && cwd != "" {
			p = filepath.Join(cwd, p)
		}
		data, err := os.ReadFile(p)
		if err != nil {
			return core.Message{}, fmt.Errorf("read attachment %s: %w", raw, err)
		}
		mt := mime.TypeByExtension(filepath.Ext(p))
		if mt == "" {
			mt = "application/octet-stream"
		}
		dataURI := "data:" + mt + ";base64," + base64.StdEncoding.EncodeToString(data)
		parts = append(parts, core.ContentPart{
			Type:     "image_url",
			ImageURL: &core.ImageURL{URL: dataURI},
		})
	}
	return core.Message{Role: core.RoleUser, Parts: parts}, nil
}
