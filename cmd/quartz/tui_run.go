package main

import (
	"context"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"strings"
	"syscall"

	"github.com/danielwijaya93/quartz/internal/auth"
	"github.com/danielwijaya93/quartz/internal/cli"
	"github.com/danielwijaya93/quartz/internal/core"
	"github.com/danielwijaya93/quartz/internal/kernel"
	"github.com/danielwijaya93/quartz/internal/providers"
	"github.com/danielwijaya93/quartz/internal/tui"
)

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
	if len(msgs) == 0 {
		msgs = append(msgs, core.TextMessage(core.RoleSystem,
			"You are Quartz, a concise, capable coding assistant. Use python or bash tools when needed."))
	}

	runner := kernel.NewRunner(kernel.RunnerConfig{})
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
		PromptLabel: "quartz",
		ModelLabel:  func() string { return fmt.Sprintf("%s/%s", sctx.Provider, sctx.Model) },
		SessionID:   func() string { return sess.ID },
		SlashCommands: tui.DefaultSlashCommands,
		HandleSlash: func(line string) (bool, string, bool) {
			sctx.Messages = msgs
			handled, out, exit := cli.HandleSlashCommand(line, sctx)
			msgs = sctx.Messages
			return handled, out, exit
		},
		RunTurn: func(turnCtx context.Context, input string, obs *core.TurnObserver) (string, error) {
			msgs = append(msgs, core.TextMessage(core.RoleUser, input))
			res, err := core.AgentLoop(turnCtx, providerAdapter{p: prov}, &kernelAdapter{
				r:          runner,
				cwd:        cwd,
				scratchDir: cwd,
				sessionID:  sess.ID,
			}, msgs, core.LoopConfig{
				Model:            sctx.Model,
				Effort:           sctx.Effort,
				MaxContextTokens: ctxTokens,
				Stream:           true,
				Observer:         obs,
			})
			if err != nil {
				return "", err
			}
			msgs = res.Messages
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
