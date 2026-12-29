package core

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"
)

const (
	// DefaultMaxTurns is the default safety limit on LLM turns per AgentLoop call.
	DefaultMaxTurns = 64
	// DefaultMaxContextTokens is the default context window size.
	DefaultMaxContextTokens = 128000
	// DefaultCompactReserveTokens is the default reserve triggering compaction.
	DefaultCompactReserveTokens = 16384
	// DefaultCellTimeout is the default execution timeout for python/bash tools.
	DefaultCellTimeout = 120 * time.Second
	// DefaultMaxCellTimeout caps requested tool timeouts.
	DefaultMaxCellTimeout = 3600 * time.Second
)

// ErrMaxTurnsExceeded is returned when AgentLoop hits LoopConfig.MaxTurns.
var ErrMaxTurnsExceeded = errors.New("core: max turns exceeded")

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
}

// LoopResult summarizes the outcome of AgentLoop.
type LoopResult struct {
	Text             string
	Messages         []Message
	Turns            int
	LastPromptTokens int
	Usage            Usage
}

func (c LoopConfig) normalized() LoopConfig {
	if len(c.Tools) == 0 {
		c.Tools = DefaultTools()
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
	lastPromptTokens := 0
	measuredCount := 0

	for turn := 1; turn <= cfg.MaxTurns; turn++ {
		if err := ctx.Err(); err != nil {
			return LoopResult{Messages: msgs, Turns: turn - 1, LastPromptTokens: lastPromptTokens, Usage: totalUsage}, err
		}

		currentTokens := sysTokens + EstimateContextTokens(msgs)
		if lastPromptTokens > 0 {
			currentTokens = lastPromptTokens + EstimateContextTokens(msgs[measuredCount:])
		}
		if currentTokens >= compactThreshold && len(msgs) > 1 {
			budget := compactThreshold - sysTokens
			if budget < 0 {
				budget = 0
			}
			compRes, compErr := CompactMessages(ctx, provider, cfg.Model, msgs, budget, cfg.KeepRecentTokens)
			if compErr != nil {
				if err := ctx.Err(); err != nil {
					return LoopResult{Messages: msgs, Turns: turn - 1, LastPromptTokens: lastPromptTokens, Usage: totalUsage}, err
				}
			} else if compRes.Changed() {
				msgs = compRes.Messages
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
			return LoopResult{Messages: msgs, Turns: turn - 1, LastPromptTokens: lastPromptTokens, Usage: totalUsage}, err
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
			}, nil
		}

		for idx, tc := range resp.ToolCalls {
			if err := ctx.Err(); err != nil {
				for _, rem := range resp.ToolCalls[idx:] {
					msgs = append(msgs, Message{
						Role:       RoleTool,
						ToolCallID: rem.ID,
						Content:    "[aborted by user]",
					})
				}
				return LoopResult{Messages: msgs, Turns: turn, LastPromptTokens: lastPromptTokens, Usage: totalUsage}, err
			}

			res, inputLabel, callErr := execToolCall(ctx, exec, tc, cfg.DefaultCellTimeout, cfg.MaxCellTimeout, cfg.ExtraToolHandler)
			if inputLabel != "" {
				obs.toolCall(tc.ID, inputLabel)
			}
			if callErr != nil {
				if err := ctx.Err(); err != nil {
					msgs = append(msgs, Message{
						Role:       RoleTool,
						ToolCallID: tc.ID,
						Content:    "[aborted by user]",
					})
					for _, rem := range resp.ToolCalls[idx+1:] {
						msgs = append(msgs, Message{
							Role:       RoleTool,
							ToolCallID: rem.ID,
							Content:    "[aborted by user]",
						})
					}
					return LoopResult{Messages: msgs, Turns: turn, LastPromptTokens: lastPromptTokens, Usage: totalUsage}, err
				}
				res = CellResult{OK: false, Stderr: callErr.Error()}
			}
			obs.toolResult(tc.ID, res)
			msgs = append(msgs, Message{
				Role:       RoleTool,
				ToolCallID: tc.ID,
				Content:    res.FormatForModel(),
			})
		}
	}

	return LoopResult{
		Messages:         msgs,
		Turns:            cfg.MaxTurns,
		LastPromptTokens: lastPromptTokens,
		Usage:            totalUsage,
	}, ErrMaxTurnsExceeded
}

func execToolCall(
	ctx context.Context,
	exec CellExecutor,
	tc ToolCall,
	defaultTimeout time.Duration,
	maxTimeout time.Duration,
	extraHandler func(ctx context.Context, name, rawArgs string) (CellResult, bool, error),
) (CellResult, string, error) {
	if exec == nil {
		return CellResult{OK: false, Stderr: "no executor configured"}, "", nil
	}
	rawArgs := strings.TrimSpace(tc.Function.Arguments)
	if rawArgs == "" {
		rawArgs = "{}"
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
			}, "", nil
		}
		timeout := resolveToolTimeout(args.Timeout, defaultTimeout, maxTimeout)
		res, err := exec.ExecPython(ctx, args.Code, timeout)
		return res, args.Code, err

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
			}, "", nil
		}
		command := args.Command
		if command == "" {
			command = args.Cmd
		}
		timeout := resolveToolTimeout(args.Timeout, defaultTimeout, maxTimeout)
		res, err := exec.ExecBash(ctx, command, timeout)
		return res, command, err

	default:
		if extraHandler != nil {
			res, handled, err := extraHandler(ctx, tc.Function.Name, rawArgs)
			if handled {
				return res, rawArgs, err
			}
		}
		return CellResult{
			OK:     false,
			Stderr: fmt.Sprintf("Unknown tool: %s. Available tools: python, bash.", tc.Function.Name),
		}, "", nil
	}
}

func resolveToolTimeout(raw *float64, defaultTimeout, maxTimeout time.Duration) time.Duration {
	if raw == nil || *raw <= 0 {
		return defaultTimeout
	}
	d := time.Duration(*raw * float64(time.Second))
	if d > maxTimeout {
		return maxTimeout
	}
	return d
}
