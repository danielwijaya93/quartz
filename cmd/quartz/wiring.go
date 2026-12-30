package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/danielwijaya93/quartz/internal/acp"
	"github.com/danielwijaya93/quartz/internal/auth"
	"github.com/danielwijaya93/quartz/internal/background"
	"github.com/danielwijaya93/quartz/internal/channels"
	"github.com/danielwijaya93/quartz/internal/core"
	"github.com/danielwijaya93/quartz/internal/jmap"
	"github.com/danielwijaya93/quartz/internal/kernel"
	"github.com/danielwijaya93/quartz/internal/mcp"
	"github.com/danielwijaya93/quartz/internal/providers"
	"github.com/danielwijaya93/quartz/internal/tools"
)

type providerAdapter struct {
	p providers.Provider
}

func (a providerAdapter) Complete(ctx context.Context, req core.CompletionRequest, onDelta func(text string)) (core.CompletionResponse, error) {
	msgs := make([]providers.Message, 0, len(req.Messages))
	for _, m := range req.Messages {
		pm := providers.Message{
			Role:             m.Role,
			Content:          m.Content,
			ToolCallID:       m.ToolCallID,
			ReasoningContent: m.ReasoningContent,
			Reasoning:        m.Reasoning,
		}
		if len(m.Parts) > 0 {
			pm.Parts = make([]providers.ContentPart, 0, len(m.Parts))
			for _, part := range m.Parts {
				pp := providers.ContentPart{Type: part.Type, Text: part.Text}
				if part.ImageURL != nil {
					pp.ImageURL = &providers.ImageURL{URL: part.ImageURL.URL}
				}
				pm.Parts = append(pm.Parts, pp)
			}
		}
		if len(m.ToolCalls) > 0 {
			pm.ToolCalls = make([]providers.ToolCall, 0, len(m.ToolCalls))
			for _, tc := range m.ToolCalls {
				pm.ToolCalls = append(pm.ToolCalls, providers.ToolCall{
					ID:               tc.ID,
					Type:             tc.Type,
					ThoughtSignature: tc.ThoughtSignature,
					Function: providers.ToolCallFunction{
						Name:      tc.Function.Name,
						Arguments: tc.Function.Arguments,
					},
				})
			}
		}
		msgs = append(msgs, pm)
	}

	tools := make([]providers.ToolDef, 0, len(req.Tools))
	for _, t := range req.Tools {
		tools = append(tools, providers.ToolDef{
			Type: t.Type,
			Function: providers.ToolFunctionSchema{
				Name:        t.Function.Name,
				Description: t.Function.Description,
				Parameters:  t.Function.Parameters,
			},
		})
	}

	preq := providers.CompletionRequest{
		Model:    req.Model,
		Messages: msgs,
		Tools:    tools,
		Effort:   req.Effort,
		Stream:   req.Stream || onDelta != nil,
	}
	var (
		resp *providers.CompletionResponse
		err  error
	)
	if preq.Stream {
		var handler providers.StreamHandler
		if onDelta != nil {
			handler = func(d providers.StreamDelta) error {
				if d.Text != "" {
					onDelta(d.Text)
				}
				return nil
			}
		}
		resp, err = a.p.Stream(ctx, preq, handler)
	} else {
		resp, err = a.p.Complete(ctx, preq)
	}
	if err != nil {
		return core.CompletionResponse{}, err
	}
	tcs := make([]core.ToolCall, 0, len(resp.ToolCalls))
	for _, tc := range resp.ToolCalls {
		tcs = append(tcs, core.ToolCall{
			ID:               tc.ID,
			Type:             tc.Type,
			ThoughtSignature: tc.ThoughtSignature,
			Function: core.ToolFunction{
				Name:      tc.Function.Name,
				Arguments: tc.Function.Arguments,
			},
		})
	}
	var costUSD float64
	if resp.Usage.CostUSD != nil {
		costUSD = *resp.Usage.CostUSD
	}
	return core.CompletionResponse{
		Text:             resp.Text,
		ReasoningContent: resp.ReasoningContent,
		Reasoning:        resp.ReasoningContent,
		ToolCalls:        tcs,
		Usage: core.Usage{
			InputTokens:  resp.Usage.InputTokens,
			OutputTokens: resp.Usage.OutputTokens,
			CachedTokens: resp.Usage.CachedTokens,
			CostUSD:      costUSD,
		},
	}, nil
}

type kernelAdapter struct {
	r           *kernel.Runner
	cwd         string
	scratchDir  string
	sessionID   string
	mu          sync.Mutex
	attachments []string
}

func (a *kernelAdapter) DrainAttachments() []string {
	a.mu.Lock()
	defer a.mu.Unlock()
	out := append([]string(nil), a.attachments...)
	a.attachments = nil
	return out
}

func (a *kernelAdapter) ExecPython(ctx context.Context, code string, timeout time.Duration) (core.CellResult, error) {
	res, err := a.r.ExecCell(ctx, code, kernel.ExecOptions{
		CWD:        a.cwd,
		ScratchDir: a.scratchDir,
		Timeout:    timeout,
		Env:        []string{"QUARTZ_SESSION_ID=" + a.sessionID},
	})
	if err != nil {
		return core.CellResult{OK: false, Stderr: err.Error()}, err
	}
	if len(res.Attachments) > 0 {
		a.mu.Lock()
		a.attachments = append(a.attachments, res.Attachments...)
		a.mu.Unlock()
	}
	imgs := make([]core.ImageAttachment, 0, len(res.Images))
	for _, im := range res.Images {
		imgs = append(imgs, core.ImageAttachment{
			MimeType: im.MimeType,
			Data:     im.DataBase64,
			Label:    im.Label,
		})
	}
	return core.CellResult{
		OK:     res.OK,
		Stdout: res.Stdout,
		Stderr: res.Stderr,
		Images: imgs,
	}, nil
}

func (a *kernelAdapter) ExecBash(ctx context.Context, cmd string, timeout time.Duration) (core.CellResult, error) {
	res, err := a.r.ExecBash(ctx, cmd, a.cwd, timeout)
	if err != nil {
		return core.CellResult{OK: false, Stderr: err.Error()}, err
	}
	return core.CellResult{
		OK:     res.OK,
		Stdout: res.Stdout,
		Stderr: res.Stderr,
	}, nil
}

type acpAdapter struct {
	mgr *acp.Manager
}

func (a acpAdapter) RunPrompt(
	ctx context.Context,
	acpSessionID string,
	cwd string,
	blocks []core.ACPBlock,
	model string,
	thoughtLevel string,
	mode string,
	onText func(string),
	onThinking func(string),
	onTool func(id, title, status string),
) (core.ACPTurnResult, error) {
	rawBlocks := make([]map[string]any, 0, len(blocks))
	for _, b := range blocks {
		m := map[string]any{"type": b.Type}
		if b.Text != "" {
			m["text"] = b.Text
		}
		if b.MimeType != "" {
			m["mimeType"] = b.MimeType
		}
		if b.Data != "" {
			m["data"] = b.Data
		}
		rawBlocks = append(rawBlocks, m)
	}
	var settings *acp.SessionSettings
	if model != "" || thoughtLevel != "" || mode != "" {
		settings = &acp.SessionSettings{
			Model:        model,
			ThoughtLevel: thoughtLevel,
			Mode:         mode,
		}
	}
	var sink acp.UpdateSink
	if onText != nil || onThinking != nil || onTool != nil {
		sink = func(update map[string]any) {
			kind, _ := update["sessionUpdate"].(string)
			switch kind {
			case "agent_message_chunk":
				if c, ok := update["content"].(map[string]any); ok {
					if t, _ := c["text"].(string); t != "" && onText != nil {
						onText(t)
					}
				}
			case "agent_thought_chunk":
				if c, ok := update["content"].(map[string]any); ok {
					if t, _ := c["text"].(string); t != "" && onThinking != nil {
						onThinking(t)
					}
				}
			case "tool_call", "tool_call_update":
				if onTool != nil {
					id, _ := update["toolCallId"].(string)
					title, _ := update["title"].(string)
					status, _ := update["status"].(string)
					onTool(id, title, status)
				}
			}
		}
	}
	res, err := a.mgr.RunPrompt(ctx, acpSessionID, cwd, rawBlocks, settings, sink)
	if err != nil {
		return core.ACPTurnResult{}, err
	}
	return core.ACPTurnResult{
		Text:         res.Text,
		StopReason:   res.StopReason,
		SessionID:    res.SessionID,
		Cwd:          cwd,
		Model:        model,
		ThoughtLevel: thoughtLevel,
		Mode:         mode,
		Warnings:     res.Warnings,
	}, nil
}

func loadOrCreateSession(sessionID, cwd, sessionsDir string) (*core.Session, []core.Message, error) {
	if sessionID != "" {
		sess, msgs, err := core.LoadSession(sessionID, sessionsDir)
		if err == nil {
			return sess, msgs, nil
		}
	}
	sess, err := core.CreateSession(cwd, sessionsDir)
	if err != nil {
		return nil, nil, err
	}
	return sess, nil, nil
}

func buildUserMessage(prompt string, images []channels.InboundImage) core.Message {
	if len(images) == 0 {
		return core.TextMessage(core.RoleUser, prompt)
	}
	parts := make([]core.ContentPart, 0, 1+len(images))
	if prompt != "" {
		parts = append(parts, core.ContentPart{Type: "text", Text: prompt})
	}
	for _, im := range images {
		mime := im.MimeType
		if mime == "" {
			mime = "image/png"
		}
		parts = append(parts, core.ContentPart{
			Type:     "image_url",
			ImageURL: &core.ImageURL{URL: fmt.Sprintf("data:%s;base64,%s", mime, im.DataBase64)},
		})
	}
	return core.MultimodalMessage(core.RoleUser, parts)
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

func buildChannelDeps() channels.CLIDeps {
	return channels.CLIDeps{
		Stdout: os.Stdout,
		Stderr: os.Stderr,
		Stdin:  os.Stdin,
		BuildHandler: func(cfg channels.GatewayConfig) (channels.TurnHandler, error) {
			settings, err := auth.LoadSettings("")
			if err != nil {
				settings = auth.DefaultSettings()
			}
			store := auth.NewStore("")
			reg := providers.NewRegistry(settings, store)
			prov, modelID, err := reg.Resolve(cfg.Provider, cfg.Model)
			if err != nil {
				return nil, fmt.Errorf("resolve provider: %w", err)
			}
			effort := reg.ResolveEffort(cfg.Provider, cfg.Effort)
			ctxTokens := reg.ResolveContextTokens(cfg.Provider, modelID)
			runner := kernel.NewRunner(kernel.RunnerConfig{})
			sessionsDir, _ := core.DefaultSessionsDir()
			cwd := cfg.Cwd
			if cwd == "" {
				cwd, _ = os.Getwd()
			}
			homeDir, _ := os.UserHomeDir()

			var mcpPool *mcp.Pool
			if mcpCfgs, err := mcp.LoadConfig(homeDir, cwd); err == nil && len(mcpCfgs) > 0 {
				mcpPool = mcp.NewPool(mcpCfgs)
			}

			bgMgr := background.NewManager()

			return func(ctx context.Context, req channels.TurnRequest) (channels.TurnResponse, error) {
				sess, msgs, err := loadOrCreateSession(req.SessionID, cwd, sessionsDir)
				if err != nil {
					return channels.TurnResponse{}, err
				}
				// Strip any legacy persisted RoleSystem messages; SystemPrompt is passed via LoopConfig.
				for len(msgs) > 0 && msgs[0].Role == core.RoleSystem {
					msgs = msgs[1:]
				}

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
							ScratchDir: req.ScratchDir,
							SessionID:  sess.ID,
							BridgeSock: bridge.SocketPath(),
						})
					}
				}

				var (
					toolReg  core.ToolRegistry
					toolDefs []core.ToolDef
					mcpRoute = make(map[string]mcp.ToolSpec)
				)
				mcpSummary := ""
				if codeMode {
					toolDefs = core.CodeModeTools()
					if mcpPool != nil {
						listCtx, cancel := context.WithTimeout(ctx, 15*time.Second)
						mcpTools, _ := mcpPool.ListAllTools(listCtx)
						cancel()
						if len(mcpTools) > 0 {
							mcpSummary = mcp.FormatToolsSummary(mcpTools)
						}
					}
				} else {
					reg := tools.DefaultRegistry(tools.Options{
						Cwd:        cwd,
						ScratchDir: req.ScratchDir,
						Kernel:     turnRunner,
						Background: bgMgr,
					})
					toolReg = reg
					toolDefs = reg.Defs()
					if mcpPool != nil {
						listCtx, cancel := context.WithTimeout(ctx, 15*time.Second)
						mcpTools, _ := mcpPool.ListAllTools(listCtx)
						cancel()
						if len(mcpTools) > 0 {
							mcpSummary = mcp.FormatToolsSummary(mcpTools)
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
						}
					}
				}

				sysPrompt := core.BuildSystemPrompt(core.PromptOptions{
					Cwd:             cwd,
					ScratchDir:      req.ScratchDir,
					Channel:         "email",
					MCPToolsSummary: mcpSummary,
					HomeDir:         homeDir,
				})
				msgs = append(msgs, buildUserMessage(req.Prompt, req.Images))

				ka := &kernelAdapter{
					r:          turnRunner,
					cwd:        cwd,
					scratchDir: req.ScratchDir,
					sessionID:  sess.ID,
				}
				var extraHandler func(ctx context.Context, name, rawArgs string) (core.CellResult, bool, error)
				if len(mcpRoute) > 0 && mcpPool != nil {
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

				res, err := core.AgentLoop(ctx, providerAdapter{p: prov}, ka, msgs, core.LoopConfig{
					Model:            modelID,
					SystemPrompt:     sysPrompt,
					Tools:            toolDefs,
					ToolRegistry:     toolReg,
					Effort:           effort,
					MaxContextTokens: ctxTokens,
					ExtraToolHandler: extraHandler,
					DrainNotices:     drainNotices,
				})
				if err != nil {
					return channels.TurnResponse{}, err
				}
				_ = sess.SaveMessages(res.Messages, res.Compacted)

				seenAtt := map[string]bool{}
				var outAtts []jmap.OutboundAttachment
				for _, p := range append(res.Attachments, ka.DrainAttachments()...) {
					if p != "" && !seenAtt[p] {
						seenAtt[p] = true
						outAtts = append(outAtts, jmap.OutboundAttachment{Path: p})
					}
				}
				replyText := strings.TrimSpace(res.Text)
				return channels.TurnResponse{
					SessionID:   sess.ID,
					Text:        replyText,
					Attachments: outAtts,
					NoReply:     replyText == "NO_REPLY",
				}, nil
			}, nil
		},
		BuildACPHandler: func(cfg channels.GatewayConfig) (channels.TurnHandler, error) {
			cwd := cfg.Cwd
			if cwd == "" {
				cwd, _ = os.Getwd()
			}
			acpCfg := acp.LoadConfig("")
			var opts []acp.ManagerOption
			if strings.TrimSpace(cfg.ACPAgent) != "" {
				opts = append(opts, acp.WithCommandArgv(strings.Fields(cfg.ACPAgent)))
			}
			mgr := acp.NewManager(cwd, &acpCfg, opts...)
			sessionsDir, _ := core.DefaultSessionsDir()
			if sessionsDir == "" {
				home, _ := os.UserHomeDir()
				sessionsDir = filepath.Join(home, ".quartz", "sessions")
			}

			return func(ctx context.Context, req channels.TurnRequest) (channels.TurnResponse, error) {
				sess, msgs, err := loadOrCreateSession(req.SessionID, cwd, sessionsDir)
				if err != nil {
					return channels.TurnResponse{}, err
				}
				msgs = append(msgs, buildUserMessage(req.Prompt, req.Images))
				replyText, updatedMsgs, err := core.ACPLoop(ctx, acpAdapter{mgr: mgr}, sess, msgs, core.ACPLoopConfig{
					Cwd:  cwd,
					Mode: acpCfg.Mode,
				})
				if err != nil {
					return channels.TurnResponse{}, err
				}
				_ = sess.SaveMessages(updatedMsgs, false)
				return channels.TurnResponse{
					SessionID: sess.ID,
					Text:      strings.TrimSpace(replyText),
				}, nil
			}, nil
		},
	}
}
