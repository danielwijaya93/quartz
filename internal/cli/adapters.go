package cli

import (
	"context"
	"strings"
	"time"

	"github.com/danielwijaya93/quartz/internal/acp"
	"github.com/danielwijaya93/quartz/internal/core"
	"github.com/danielwijaya93/quartz/internal/kernel"
	"github.com/danielwijaya93/quartz/internal/providers"
)

// providerAdapter adapts providers.Provider to core.LLMProvider.
type providerAdapter struct {
	provider providers.Provider
}

func (a *providerAdapter) Complete(ctx context.Context, req core.CompletionRequest, onDelta func(text string)) (core.CompletionResponse, error) {
	pReq := providers.CompletionRequest{
		Model:    req.Model,
		Messages: toProviderMessages(req.Messages),
		Tools:    toProviderTools(req.Tools),
		Effort:   req.Effort,
		Stream:   req.Stream || onDelta != nil,
	}

	var (
		resp *providers.CompletionResponse
		err  error
	)
	if pReq.Stream {
		resp, err = a.provider.Stream(ctx, pReq, func(d providers.StreamDelta) error {
			if onDelta != nil && d.Text != "" {
				onDelta(d.Text)
			}
			return nil
		})
	} else {
		resp, err = a.provider.Complete(ctx, pReq)
	}
	if err != nil {
		return core.CompletionResponse{}, err
	}

	var cost float64
	if resp.Usage.CostUSD != nil {
		cost = *resp.Usage.CostUSD
	}
	out := core.CompletionResponse{
		Text:             resp.Text,
		ReasoningContent: resp.ReasoningContent,
		ToolCalls:        fromProviderToolCalls(resp.ToolCalls),
		Usage: core.Usage{
			InputTokens:  resp.Usage.InputTokens,
			OutputTokens: resp.Usage.OutputTokens,
			CachedTokens: resp.Usage.CachedTokens,
			CostUSD:      cost,
		},
	}
	return out, nil
}

func toProviderMessages(msgs []core.Message) []providers.Message {
	out := make([]providers.Message, len(msgs))
	for i, m := range msgs {
		pm := providers.Message{
			Role:             m.Role,
			Content:          m.Content,
			ToolCalls:        toProviderToolCalls(m.ToolCalls),
			ToolCallID:       m.ToolCallID,
			ReasoningContent: m.ReasoningContent,
			Reasoning:        m.Reasoning,
		}
		if len(m.Parts) > 0 {
			parts := make([]providers.ContentPart, len(m.Parts))
			for j, p := range m.Parts {
				cp := providers.ContentPart{
					Type: p.Type,
					Text: p.Text,
				}
				if p.ImageURL != nil {
					cp.ImageURL = &providers.ImageURL{URL: p.ImageURL.URL}
				}
				parts[j] = cp
			}
			pm.Parts = parts
		}
		out[i] = pm
	}
	return out
}

func toProviderToolCalls(tcs []core.ToolCall) []providers.ToolCall {
	if len(tcs) == 0 {
		return nil
	}
	out := make([]providers.ToolCall, len(tcs))
	for i, tc := range tcs {
		out[i] = providers.ToolCall{
			ID:   tc.ID,
			Type: tc.Type,
			Function: providers.ToolCallFunction{
				Name:      tc.Function.Name,
				Arguments: tc.Function.Arguments,
			},
			ThoughtSignature: tc.ThoughtSignature,
		}
	}
	return out
}

func fromProviderToolCalls(tcs []providers.ToolCall) []core.ToolCall {
	if len(tcs) == 0 {
		return nil
	}
	out := make([]core.ToolCall, len(tcs))
	for i, tc := range tcs {
		out[i] = core.ToolCall{
			ID:   tc.ID,
			Type: tc.Type,
			Function: core.ToolFunction{
				Name:      tc.Function.Name,
				Arguments: tc.Function.Arguments,
			},
			ThoughtSignature: tc.ThoughtSignature,
		}
	}
	return out
}

func toProviderTools(tools []core.ToolDef) []providers.ToolDef {
	if len(tools) == 0 {
		return nil
	}
	out := make([]providers.ToolDef, len(tools))
	for i, t := range tools {
		out[i] = providers.ToolDef{
			Type: t.Type,
			Function: providers.ToolFunctionSchema{
				Name:        t.Function.Name,
				Description: t.Function.Description,
				Parameters:  t.Function.Parameters,
			},
		}
	}
	return out
}

// kernelAdapter adapts *kernel.Runner to core.CellExecutor.
type kernelAdapter struct {
	runner *kernel.Runner
	cwd    string
}

func (a *kernelAdapter) ExecPython(ctx context.Context, code string, timeout time.Duration) (core.CellResult, error) {
	res, err := a.runner.ExecCell(ctx, code, kernel.ExecOptions{
		CWD:     a.cwd,
		Timeout: timeout,
	})
	if err != nil {
		return core.CellResult{}, err
	}
	var imgs []core.ImageAttachment
	if len(res.Images) > 0 {
		imgs = make([]core.ImageAttachment, len(res.Images))
		for i, img := range res.Images {
			imgs[i] = core.ImageAttachment{
				MimeType: img.MimeType,
				Data:     img.DataBase64,
				Label:    img.Label,
			}
		}
	}
	return core.CellResult{
		OK:     res.OK,
		Stdout: res.Stdout,
		Stderr: res.Stderr,
		Images: imgs,
	}, nil
}

func (a *kernelAdapter) ExecBash(ctx context.Context, cmd string, timeout time.Duration) (core.CellResult, error) {
	res, err := a.runner.ExecBash(ctx, cmd, a.cwd, timeout)
	if err != nil {
		return core.CellResult{}, err
	}
	return core.CellResult{
		OK:     res.OK,
		Stdout: res.Stdout,
		Stderr: res.Stderr,
	}, nil
}

// acpAdapter adapts *acp.Manager to core.ACPRunner.
type acpAdapter struct {
	mgr *acp.Manager
}

func (a *acpAdapter) RunPrompt(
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

	onUpdate := func(update map[string]any) {
		kind, _ := update["sessionUpdate"].(string)
		switch kind {
		case "agent_message_chunk":
			if content, ok := update["content"].(map[string]any); ok {
				if text, _ := content["text"].(string); text != "" && onText != nil {
					onText(text)
				}
			}
		case "agent_thought_chunk":
			if content, ok := update["content"].(map[string]any); ok {
				if text, _ := content["text"].(string); text != "" && onThinking != nil {
					onThinking(text)
				}
			}
		case "tool_call", "tool_call_update":
			if onTool != nil {
				id, _ := update["toolCallId"].(string)
				if id == "" {
					id, _ = update["tool_call_id"].(string)
				}
				title, _ := update["title"].(string)
				status, _ := update["status"].(string)
				onTool(id, title, status)
			}
		}
	}

	res, err := a.mgr.RunPrompt(ctx, acpSessionID, cwd, rawBlocks, settings, onUpdate)
	if err != nil {
		return core.ACPTurnResult{}, err
	}
	return core.ACPTurnResult{
		Text:         strings.TrimSpace(res.Text),
		StopReason:   res.StopReason,
		SessionID:    res.SessionID,
		Cwd:          cwd,
		Model:        model,
		ThoughtLevel: thoughtLevel,
		Mode:         mode,
		Warnings:     res.Warnings,
	}, nil
}
