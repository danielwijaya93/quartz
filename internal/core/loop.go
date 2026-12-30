package core

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strings"
	"sync"
	"time"
)

const (
	// DefaultMaxTurns is the default safety limit on LLM turns per AgentLoop call.
	DefaultMaxTurns = 200
	// DefaultMaxContextTokens is the default context window size.
	DefaultMaxContextTokens = 128000
	// DefaultCompactReserveTokens is the default reserve triggering compaction.
	DefaultCompactReserveTokens = 16384
	// DefaultCellTimeout is the default execution timeout for python/bash tools.
	DefaultCellTimeout = 120 * time.Second
	// DefaultMaxCellTimeout caps requested tool timeouts.
	DefaultMaxCellTimeout = 3600 * time.Second
	// maxParallelReadOnlyTools bounds concurrent read-only tool calls per batch.
	maxParallelReadOnlyTools = 8
)

// ErrMaxTurnsExceeded is returned when AgentLoop hits LoopConfig.MaxTurns.
var ErrMaxTurnsExceeded = errors.New("core: max turns exceeded")

// CodeModeTools returns Quartz's faithful 1-tool Code Mode definition (`ipython`),
// matching original Python Quartz's single stateless Python REPL tool.
func CodeModeTools() []ToolDef {
	return []ToolDef{
		{
			Type: "function",
			Function: ToolFunctionDef{
				Name: "ipython",
				Description: "Execute Python code in a fresh stateless CPython process with top-level `await`. " +
					"Variables do not persist across calls; batch related steps in one cell. " +
					"Default cell timeout is 120 seconds; pass `timeout` (seconds) higher upfront for " +
					"known long work (builds, tests, installs). On timeout the cell is killed: re-call " +
					"with a larger `timeout`, split the work, or run long commands via `bash(..., background=True)` " +
					"(never poll).",
				Parameters: map[string]any{
					"type": "object",
					"properties": map[string]any{
						"code": map[string]any{
							"type":        "string",
							"description": "Python code to execute in a stateless CPython cell.",
						},
						"timeout": map[string]any{
							"type": "number",
							"description": "Optional cell execution timeout in seconds (default 120, max 3600). " +
								"Set higher upfront for known long work. On timeout the cell is killed; " +
								"the result says to re-call with a larger timeout or split the work.",
						},
					},
					"required": []string{"code"},
				},
			},
		},
	}
}

// DefaultTools returns the tool definitions exposed by AgentLoop: python and bash.
func DefaultTools() []ToolDef {
	return []ToolDef{
		{
			Type: "function",
			Function: ToolFunctionDef{
				Name:        "python",
				Description: "Execute Python code in a stateless cell.",
				Parameters: map[string]any{
					"type": "object",
					"properties": map[string]any{
						"code": map[string]any{
							"type":        "string",
							"description": "Python code to execute.",
						},
						"timeout": map[string]any{
							"type":        "number",
							"description": "Optional execution timeout in seconds.",
						},
					},
					"required": []string{"code"},
				},
			},
		},
		{
			Type: "function",
			Function: ToolFunctionDef{
				Name:        "bash",
				Description: "Execute a bash shell command.",
				Parameters: map[string]any{
					"type": "object",
					"properties": map[string]any{
						"command": map[string]any{
							"type":        "string",
							"description": "Shell command to execute.",
						},
						"timeout": map[string]any{
							"type":        "number",
							"description": "Optional execution timeout in seconds.",
						},
					},
					"required": []string{"command"},
				},
			},
		},
	}
}

// LoopConfig configures one AgentLoop run.
type LoopConfig struct {
	Model                string
	SystemPrompt         string
	Tools                []ToolDef
	MaxTurns             int
	MaxContextTokens     int
	CompactReserveTokens int
	KeepRecentTokens     int
	DefaultCellTimeout   time.Duration
	MaxCellTimeout       time.Duration
	Stream               bool
	Effort               string
	Observer             *TurnObserver
	// ExtraToolHandler optionally handles non-builtin tools (e.g. MCP tools).
	// Return handled=false to fall through to the unknown-tool error.
	ExtraToolHandler func(ctx context.Context, name, rawArgs string) (CellResult, bool, error)
	// ToolRegistry, when non-nil, supplies Go-native tool definitions,
	// read-only metadata for parallel execution, and tool dispatch.
	ToolRegistry ToolRegistry
	// OnUsage, when non-nil, is called after each LLM completion with that turn's usage.
	OnUsage func(Usage)
	// DisableMeter suppresses the per-step `[harness]` status footer when true.
	DisableMeter bool
	// DrainNotices, when non-nil, returns pending async harness notices
	// (e.g. `[bash-done ...]`, `[cron ...]`) to inject before the next LLM call.
	DrainNotices func() []string
}

// LoopResult summarizes the outcome of AgentLoop.
type LoopResult struct {
	Text             string
	Messages         []Message
	Turns            int
	LastPromptTokens int
	Usage            Usage
	Compacted        bool
	Attachments      []string
}

func (c LoopConfig) normalized() LoopConfig {
	if len(c.Tools) == 0 {
		if c.ToolRegistry != nil {
			c.Tools = c.ToolRegistry.Defs()
		} else {
			c.Tools = DefaultTools()
		}
	}
	if c.MaxTurns <= 0 {
		c.MaxTurns = DefaultMaxTurns
	}
	if c.MaxContextTokens <= 0 {
		c.MaxContextTokens = DefaultMaxContextTokens
	}
	if c.CompactReserveTokens <= 0 {
		c.CompactReserveTokens = DefaultCompactReserveTokens
	}
	if c.KeepRecentTokens <= 0 {
		c.KeepRecentTokens = DefaultKeepRecentTokens
	}
	if c.DefaultCellTimeout <= 0 {
		c.DefaultCellTimeout = DefaultCellTimeout
	}
	if c.MaxCellTimeout <= 0 {
		c.MaxCellTimeout = DefaultMaxCellTimeout
	}
	return c
}

// AgentLoop runs the multi-turn LLM + tool execution loop (python & bash tools)
// with context compaction, max-turn guard, observer callbacks, and ctx cancellation.
func AgentLoop(
	ctx context.Context,
	provider LLMProvider,
	exec CellExecutor,
	messages []Message,
	cfg LoopConfig,
) (LoopResult, error) {
	cfg = cfg.normalized()
	obs := cfg.Observer

	msgs := RepairDanglingToolCalls(messages)
	sysTokens := 0
	if cfg.SystemPrompt != "" {
		sysTokens = EstimateMessageTokens(TextMessage(RoleSystem, cfg.SystemPrompt))
	}
	compactThreshold := cfg.MaxContextTokens - cfg.CompactReserveTokens
	if compactThreshold < 4096 {
		compactThreshold = 4096
	}

	var totalUsage Usage
	var allAttachments []string
	lastPromptTokens := 0
	measuredCount := 0
	everCompacted := false

	for turn := 1; turn <= cfg.MaxTurns; turn++ {
		if err := ctx.Err(); err != nil {
			return LoopResult{Messages: msgs, Turns: turn - 1, LastPromptTokens: lastPromptTokens, Usage: totalUsage, Compacted: everCompacted}, err
		}
		if cfg.DrainNotices != nil {
			for _, notice := range cfg.DrainNotices() {
				if strings.TrimSpace(notice) != "" {
					msgs = append(msgs, TextMessage(RoleUser, notice))
				}
			}
		}

		estMsgs := EstimateContextTokens(msgs)
		currentTokens := sysTokens + estMsgs
		triggeredByProvider := false
		if lastPromptTokens > 0 {
			currentTokens = lastPromptTokens + EstimateContextTokens(msgs[measuredCount:])
			triggeredByProvider = true
		}
		if currentTokens >= compactThreshold && len(msgs) > 1 {
			budget := compactThreshold - sysTokens
			if budget < 0 {
				budget = 0
			}
			// Avoid compaction deadlock when provider reports InputTokens > threshold
			// while local char/4 estimation is still <= budget.
			if triggeredByProvider && estMsgs <= budget {
				budget = 0
			}
			compRes, compErr := CompactMessages(ctx, provider, cfg.Model, msgs, budget, cfg.KeepRecentTokens)
			if compErr != nil {
				if err := ctx.Err(); err != nil {
					return LoopResult{Messages: msgs, Turns: turn - 1, LastPromptTokens: lastPromptTokens, Usage: totalUsage, Compacted: everCompacted}, err
				}
			} else if compRes.Changed() {
				msgs = compRes.Messages
				everCompacted = true
				obs.compaction(compRes)
				lastPromptTokens = sysTokens + compRes.EstimatedTokensAfter
				measuredCount = len(msgs)
			}
		}

		wireMsgs := make([]Message, 0, len(msgs)+1)
		if cfg.SystemPrompt != "" {
			wireMsgs = append(wireMsgs, TextMessage(RoleSystem, cfg.SystemPrompt))
		}
		wireMsgs = append(wireMsgs, stripReasoning(msgs)...)

		obs.status("Thinking...")
		var streamedThinking bool
		resp, err := provider.Complete(ctx, CompletionRequest{
			Model:    cfg.Model,
			Messages: wireMsgs,
			Tools:    cfg.Tools,
			Effort:   cfg.Effort,
			Stream:   cfg.Stream,
		}, func(delta string) {
			if delta != "" {
				if !streamedThinking {
					obs.status("")
					streamedThinking = true
				}
				obs.textDelta(delta)
			}
		})
		obs.status("")
		if err != nil {
			return LoopResult{Messages: msgs, Turns: turn - 1, LastPromptTokens: lastPromptTokens, Usage: totalUsage, Compacted: everCompacted}, err
		}
		if resp.Reasoning != "" {
			obs.thinkingDelta(resp.Reasoning)
		}

		if resp.Usage.InputTokens > 0 {
			lastPromptTokens = resp.Usage.InputTokens
			measuredCount = len(msgs)
		}
		totalUsage.InputTokens += resp.Usage.InputTokens
		totalUsage.OutputTokens += resp.Usage.OutputTokens
		totalUsage.CachedTokens += resp.Usage.CachedTokens
		totalUsage.CostUSD += resp.Usage.CostUSD
		if cfg.OnUsage != nil {
			cfg.OnUsage(resp.Usage)
		}

		assistantMsg := Message{
			Role:             RoleAssistant,
			Content:          resp.Text,
			ToolCalls:        resp.ToolCalls,
			ReasoningContent: resp.ReasoningContent,
			Reasoning:        resp.Reasoning,
		}
		msgs = append(msgs, assistantMsg)

		if len(resp.ToolCalls) == 0 {
			return LoopResult{
				Text:             strings.TrimSpace(resp.Text),
				Messages:         msgs,
				Turns:            turn,
				LastPromptTokens: lastPromptTokens,
				Usage:            totalUsage,
				Compacted:        everCompacted,
				Attachments:      allAttachments,
			}, nil
		}

		for idx := 0; idx < len(resp.ToolCalls); {
			if err := ctx.Err(); err != nil {
				for _, rem := range resp.ToolCalls[idx:] {
					msgs = append(msgs, Message{
						Role:       RoleTool,
						ToolCallID: rem.ID,
						Content:    "[aborted by user]",
					})
				}
				return LoopResult{Messages: msgs, Turns: turn, LastPromptTokens: lastPromptTokens, Usage: totalUsage, Compacted: everCompacted}, err
			}

			// Batch consecutive read-only tool calls to run concurrently.
			batchEnd := idx + 1
			if cfg.ToolRegistry != nil && cfg.ToolRegistry.IsReadOnly(resp.ToolCalls[idx].Function.Name) {
				for batchEnd < len(resp.ToolCalls) && cfg.ToolRegistry.IsReadOnly(resp.ToolCalls[batchEnd].Function.Name) {
					batchEnd++
				}
			}
			batch := resp.ToolCalls[idx:batchEnd]

			// Fire OnToolCall BEFORE execution with tool name and concise summary.
			for _, tc := range batch {
				obs.toolCall(tc.Function.Name, summarizeToolArgs(tc.Function.Arguments))
			}

			type batchOutcome struct {
				res CellResult
				err error
			}
			outcomes := make([]batchOutcome, len(batch))
			if len(batch) == 1 {
				res, callErr := execToolCall(ctx, exec, batch[0], cfg.DefaultCellTimeout, cfg.MaxCellTimeout, cfg.ExtraToolHandler, cfg.ToolRegistry)
				outcomes[0] = batchOutcome{res: res, err: callErr}
			} else {
				sem := make(chan struct{}, maxParallelReadOnlyTools)
				var wg sync.WaitGroup
				for bi, tc := range batch {
					wg.Add(1)
					go func(i int, call ToolCall) {
						defer wg.Done()
						select {
						case sem <- struct{}{}:
							defer func() { <-sem }()
						case <-ctx.Done():
							outcomes[i] = batchOutcome{err: ctx.Err()}
							return
						}
						res, callErr := execToolCall(ctx, exec, call, cfg.DefaultCellTimeout, cfg.MaxCellTimeout, cfg.ExtraToolHandler, cfg.ToolRegistry)
						outcomes[i] = batchOutcome{res: res, err: callErr}
					}(bi, tc)
				}
				wg.Wait()
			}

			var imageParts []ContentPart
			for bi, tc := range batch {
				out := outcomes[bi]
				if out.err != nil {
					if err := ctx.Err(); err != nil {
						msgs = append(msgs, Message{
							Role:       RoleTool,
							ToolCallID: tc.ID,
							Content:    "[aborted by user]",
						})
						for _, rem := range resp.ToolCalls[idx+bi+1:] {
							msgs = append(msgs, Message{
								Role:       RoleTool,
								ToolCallID: rem.ID,
								Content:    "[aborted by user]",
							})
						}
						return LoopResult{Messages: msgs, Turns: turn, LastPromptTokens: lastPromptTokens, Usage: totalUsage, Compacted: everCompacted}, err
					}
					out.res = CellResult{OK: false, Stderr: out.err.Error()}
				}
				obs.toolResult(tc.ID, out.res)
				if len(out.res.Attachments) > 0 {
					allAttachments = append(allAttachments, out.res.Attachments...)
				}
				msgs = append(msgs, Message{
					Role:       RoleTool,
					ToolCallID: tc.ID,
					Content:    out.res.FormatForModel(),
				})
				for _, img := range out.res.Images {
					if img.Data == "" {
						continue
					}
					mime := img.MimeType
					if mime == "" {
						mime = "image/png"
					}
					label := img.Label
					if label != "" {
						imageParts = append(imageParts, ContentPart{Type: "text", Text: fmt.Sprintf("[image: %s]", label)})
					}
					imageParts = append(imageParts, ContentPart{
						Type: "image_url",
						ImageURL: &ImageURL{
							URL: fmt.Sprintf("data:%s;base64,%s", mime, img.Data),
						},
					})
				}
			}
			if len(imageParts) > 0 {
				msgs = append(msgs, MultimodalMessage(RoleUser, imageParts))
			}
			idx = batchEnd
		}

		if !cfg.DisableMeter {
			ctxTokens := sysTokens + EstimateContextTokens(msgs)
			if lastPromptTokens > 0 {
				ctxTokens = lastPromptTokens + EstimateContextTokens(msgs[measuredCount:])
			}
			meterText := FormatMeter(
				turn,
				ctxTokens,
				cfg.MaxContextTokens,
				totalUsage.InputTokens,
				totalUsage.CachedTokens,
				totalUsage.OutputTokens,
				totalUsage.CostUSD,
			)
			if len(msgs) > 0 && msgs[len(msgs)-1].Role == RoleUser && len(msgs[len(msgs)-1].Parts) > 0 {
				msgs[len(msgs)-1].Parts = append(msgs[len(msgs)-1].Parts, ContentPart{Type: "text", Text: meterText})
			} else if len(msgs) > 0 && msgs[len(msgs)-1].Role == RoleTool {
				if msgs[len(msgs)-1].Content != "" {
					msgs[len(msgs)-1].Content += "\n" + meterText
				} else {
					msgs[len(msgs)-1].Content = meterText
				}
			} else {
				msgs = append(msgs, TextMessage(RoleUser, meterText))
			}
		}
	}

	return LoopResult{
		Messages:         msgs,
		Turns:            cfg.MaxTurns,
		LastPromptTokens: lastPromptTokens,
		Usage:            totalUsage,
		Compacted:        everCompacted,
		Attachments:      allAttachments,
	}, ErrMaxTurnsExceeded
}

func summarizeToolArgs(rawArgs string) string {
	trimmed := strings.TrimSpace(rawArgs)
	if trimmed == "" || trimmed == "{}" {
		return ""
	}
	var m map[string]any
	if json.Unmarshal([]byte(trimmed), &m) == nil {
		for _, k := range []string{"command", "cmd", "code", "path", "pattern"} {
			if v, ok := m[k].(string); ok && v != "" {
				return truncateSummary(v, 200)
			}
		}
		if ps, ok := m["paths"].([]any); ok && len(ps) > 0 {
			var names []string
			for _, p := range ps {
				if s, ok := p.(string); ok {
					names = append(names, s)
				}
			}
			if len(names) > 0 {
				return truncateSummary(strings.Join(names, ", "), 200)
			}
		}
	}
	return truncateSummary(trimmed, 200)
}

func truncateSummary(s string, maxRunes int) string {
	s = strings.ReplaceAll(s, "\n", " ")
	r := []rune(s)
	if len(r) <= maxRunes {
		return s
	}
	return string(r[:maxRunes]) + "…"
}

func execToolCall(
	ctx context.Context,
	exec CellExecutor,
	tc ToolCall,
	defaultTimeout time.Duration,
	maxTimeout time.Duration,
	extraHandler func(ctx context.Context, name, rawArgs string) (CellResult, bool, error),
	registry ToolRegistry,
) (CellResult, error) {
	rawArgs := strings.TrimSpace(tc.Function.Arguments)
	if rawArgs == "" {
		rawArgs = "{}"
	}

	if registry != nil {
		res, err := registry.Execute(ctx, tc.Function.Name, rawArgs)
		if err == nil || !errors.Is(err, ErrUnknownTool) {
			return res, err
		}
		if extraHandler != nil {
			res, handled, extraErr := extraHandler(ctx, tc.Function.Name, rawArgs)
			if handled {
				return res, extraErr
			}
		}
		return CellResult{
			OK:     false,
			Stderr: fmt.Sprintf("Unknown tool: %s.", tc.Function.Name),
		}, nil
	}

	if exec == nil {
		return CellResult{OK: false, Stderr: "no executor configured"}, nil
	}

	switch tc.Function.Name {
	case "python", "ipython":
		var args struct {
			Code    string   `json:"code"`
			Timeout *float64 `json:"timeout"`
		}
		if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
			return CellResult{
				OK:     false,
				Stderr: fmt.Sprintf("Invalid JSON arguments for %s: %v. Pass a JSON object with a 'code' string.", tc.Function.Name, err),
			}, nil
		}
		timeout := resolveToolTimeout(args.Timeout, defaultTimeout, maxTimeout)
		return exec.ExecPython(ctx, args.Code, timeout)

	case "bash":
		var args struct {
			Command string   `json:"command"`
			Cmd     string   `json:"cmd"`
			Timeout *float64 `json:"timeout"`
		}
		if err := json.Unmarshal([]byte(rawArgs), &args); err != nil {
			return CellResult{
				OK:     false,
				Stderr: fmt.Sprintf("Invalid JSON arguments for bash: %v. Pass a JSON object with a 'command' string.", err),
			}, nil
		}
		command := args.Command
		if command == "" {
			command = args.Cmd
		}
		timeout := resolveToolTimeout(args.Timeout, defaultTimeout, maxTimeout)
		return exec.ExecBash(ctx, command, timeout)

	default:
		if extraHandler != nil {
			res, handled, err := extraHandler(ctx, tc.Function.Name, rawArgs)
			if handled {
				return res, err
			}
		}
		return CellResult{
			OK:     false,
			Stderr: fmt.Sprintf("Unknown tool: %s. Available tools: python, bash.", tc.Function.Name),
		}, nil
	}
}

// ErrUnknownTool is returned by a ToolRegistry when a tool name is not registered.
var ErrUnknownTool = errors.New("core: unknown tool")

func resolveToolTimeout(raw *float64, defaultTimeout, maxTimeout time.Duration) time.Duration {
	if raw == nil {
		return defaultTimeout
	}
	v := *raw
	if math.IsNaN(v) || math.IsInf(v, 0) || v <= 0 {
		return defaultTimeout
	}
	maxSec := maxTimeout.Seconds()
	if v >= maxSec {
		return maxTimeout
	}
	return time.Duration(v * float64(time.Second))
}
