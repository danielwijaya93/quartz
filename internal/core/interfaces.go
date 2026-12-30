// Package core implements Quartz's agent loop, session persistence,
// context compaction, and direct ACP loop using decoupled interfaces so
// concrete providers, kernels, and ACP transports are wired at the edge.
package core

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"
)

// Chat message roles.
const (
	RoleSystem    = "system"
	RoleUser      = "user"
	RoleAssistant = "assistant"
	RoleTool      = "tool"
)

// ImageURL holds the URL payload (typically a data:<mime>;base64,... URI) for an image part.
type ImageURL struct {
	URL string `json:"url"`
}

// ContentPart represents one item in a multimodal message content array.
type ContentPart struct {
	Type     string    `json:"type"`
	Text     string    `json:"text,omitempty"`
	ImageURL *ImageURL `json:"image_url,omitempty"`
}

// ToolFunction carries the function name and JSON-encoded arguments of a tool call.
type ToolFunction struct {
	Name      string `json:"name"`
	Arguments string `json:"arguments"`
}

// ToolCall represents an assistant-requested tool invocation.
type ToolCall struct {
	ID               string       `json:"id"`
	Type             string       `json:"type"`
	Function         ToolFunction `json:"function"`
	ThoughtSignature string       `json:"thought_signature,omitempty"`
}

// Message is the wire-compatible chat message representation matching Python
// Quartz's session_codec.py JSONL format.
//
// When Parts is non-empty, content marshals as a JSON array of ContentPart.
// Otherwise content marshals as a JSON string (or null for assistant messages
// with tool_calls and empty text).
type Message struct {
	Role             string        `json:"role"`
	Content          string        `json:"-"`
	Parts            []ContentPart `json:"-"`
	ToolCalls        []ToolCall    `json:"tool_calls,omitempty"`
	ToolCallID       string        `json:"tool_call_id,omitempty"`
	ReasoningContent string        `json:"reasoning_content,omitempty"`
	Reasoning        string        `json:"reasoning,omitempty"`
}

// TextMessage constructs a plain-text chat message.
func TextMessage(role, content string) Message {
	return Message{Role: role, Content: content}
}

// MultimodalMessage constructs a message with structured content parts.
func MultimodalMessage(role string, parts []ContentPart) Message {
	return Message{Role: role, Parts: parts}
}

// MarshalJSON encodes Message using Python Quartz's OpenAI-compatible JSONL schema.
func (m Message) MarshalJSON() ([]byte, error) {
	type rawMsg struct {
		Role             string     `json:"role"`
		Content          any        `json:"content"`
		ToolCalls        []ToolCall `json:"tool_calls,omitempty"`
		ToolCallID       string     `json:"tool_call_id,omitempty"`
		ReasoningContent string     `json:"reasoning_content,omitempty"`
		Reasoning        string     `json:"reasoning,omitempty"`
	}
	var content any
	switch {
	case len(m.Parts) > 0:
		content = m.Parts
	case m.Role == RoleAssistant && m.Content == "" && len(m.ToolCalls) > 0:
		content = nil
	default:
		content = m.Content
	}
	return json.Marshal(rawMsg{
		Role:             m.Role,
		Content:          content,
		ToolCalls:        m.ToolCalls,
		ToolCallID:       m.ToolCallID,
		ReasoningContent: m.ReasoningContent,
		Reasoning:        m.Reasoning,
	})
}

// UnmarshalJSON decodes Message from either string content, array content, or null.
func (m *Message) UnmarshalJSON(data []byte) error {
	type rawMsg struct {
		Role             string          `json:"role"`
		Content          json.RawMessage `json:"content"`
		ToolCalls        []ToolCall      `json:"tool_calls,omitempty"`
		ToolCallID       string          `json:"tool_call_id,omitempty"`
		ReasoningContent string          `json:"reasoning_content,omitempty"`
		Reasoning        string          `json:"reasoning,omitempty"`
	}
	var r rawMsg
	if err := json.Unmarshal(data, &r); err != nil {
		return err
	}
	m.Role = r.Role
	m.ToolCalls = r.ToolCalls
	m.ToolCallID = r.ToolCallID
	m.ReasoningContent = r.ReasoningContent
	m.Reasoning = r.Reasoning
	m.Content = ""
	m.Parts = nil

	trimmed := strings.TrimSpace(string(r.Content))
	if trimmed == "" || trimmed == "null" {
		return nil
	}
	if strings.HasPrefix(trimmed, `"`) {
		return json.Unmarshal(r.Content, &m.Content)
	}
	if strings.HasPrefix(trimmed, "[") {
		return json.Unmarshal(r.Content, &m.Parts)
	}
	m.Content = trimmed
	return nil
}

// TextContent returns the plain-text view of a message's content.
func (m Message) TextContent() string {
	if len(m.Parts) == 0 {
		return m.Content
	}
	var texts []string
	for _, p := range m.Parts {
		if p.Type == "text" && p.Text != "" {
			texts = append(texts, p.Text)
		}
	}
	return strings.Join(texts, "\n")
}

// ToolFunctionDef describes a callable tool's name, description, and JSON schema parameters.
type ToolFunctionDef struct {
	Name        string         `json:"name"`
	Description string         `json:"description"`
	Parameters  map[string]any `json:"parameters"`
}

// ToolDef is an OpenAI-style function tool definition.
type ToolDef struct {
	Type     string          `json:"type"`
	Function ToolFunctionDef `json:"function"`
}

// Usage captures token counts and optional cost from a single LLM completion.
type Usage struct {
	InputTokens  int     `json:"input_tokens"`
	OutputTokens int     `json:"output_tokens"`
	CachedTokens int     `json:"cached_tokens,omitempty"`
	CostUSD      float64 `json:"cost_usd,omitempty"`
}

// CompletionRequest is passed to LLMProvider.Complete.
type CompletionRequest struct {
	Model    string    `json:"model"`
	Messages []Message `json:"messages"`
	Tools    []ToolDef `json:"tools,omitempty"`
	Effort   string    `json:"effort,omitempty"`
	Stream   bool      `json:"stream,omitempty"`
}

// CompletionResponse is returned by LLMProvider.Complete.
type CompletionResponse struct {
	Text             string     `json:"text"`
	ReasoningContent string     `json:"reasoning_content,omitempty"`
	Reasoning        string     `json:"reasoning,omitempty"`
	ToolCalls        []ToolCall `json:"tool_calls,omitempty"`
	Usage            Usage      `json:"usage"`
}

// LLMProvider abstracts a chat-completion backend.
type LLMProvider interface {
	Complete(ctx context.Context, req CompletionRequest, onDelta func(text string)) (CompletionResponse, error)
}

// ImageAttachment holds a base64-encoded image emitted by a tool cell.
type ImageAttachment struct {
	MimeType string `json:"mime_type"`
	Data     string `json:"data"`
	Label    string `json:"label,omitempty"`
}

// CellResult represents the outcome of executing a tool call, python cell, or bash command.
type CellResult struct {
	OK          bool              `json:"ok"`
	Stdout      string            `json:"stdout"`
	Stderr      string            `json:"stderr"`
	Result      string            `json:"result"`
	Images      []ImageAttachment `json:"images,omitempty"`
	Attachments []string          `json:"attachments,omitempty"`
}

// FormatForModel formats a CellResult into concise text suitable for a tool message.
func (r CellResult) FormatForModel() string {
	var parts []string
	if r.Stdout != "" {
		parts = append(parts, r.Stdout)
	}
	if r.Stderr != "" {
		parts = append(parts, "STDERR:\n"+r.Stderr)
	}
	if r.Result != "" {
		parts = append(parts, r.Result)
	}
	if len(parts) == 0 {
		if r.OK {
			return "(no output)"
		}
		return fmt.Sprintf("Execution failed (ok=%v)", r.OK)
	}
	return strings.Join(parts, "\n")
}

// CellExecutor executes python cells and bash commands for AgentLoop.
type CellExecutor interface {
	ExecPython(ctx context.Context, code string, timeout time.Duration) (CellResult, error)
	ExecBash(ctx context.Context, cmd string, timeout time.Duration) (CellResult, error)
}

// ToolRegistry provides Go-native tool definitions, read-only classification,
// and execution for AgentLoop without creating an import cycle with internal/tools.
type ToolRegistry interface {
	Defs() []ToolDef
	Execute(ctx context.Context, name, rawArgs string) (CellResult, error)
	IsReadOnly(name string) bool
}

// ACPBlock is a single content block forwarded to an ACP agent prompt turn.
type ACPBlock struct {
	Type     string `json:"type"`
	Text     string `json:"text,omitempty"`
	MimeType string `json:"mimeType,omitempty"`
	Data     string `json:"data,omitempty"`
}

// ACPTurnResult is returned by ACPRunner.RunPrompt.
type ACPTurnResult struct {
	Text         string   `json:"text"`
	StopReason   string   `json:"stop_reason,omitempty"`
	SessionID    string   `json:"session_id,omitempty"`
	Cwd          string   `json:"cwd,omitempty"`
	Model        string   `json:"model,omitempty"`
	ThoughtLevel string   `json:"thought_level,omitempty"`
	Mode         string   `json:"mode,omitempty"`
	Warnings     []string `json:"warnings,omitempty"`
}

// ACPRunner forwards a user prompt turn directly to an external ACP agent session.
type ACPRunner interface {
	RunPrompt(
		ctx context.Context,
		acpSessionID string,
		cwd string,
		blocks []ACPBlock,
		model string,
		thoughtLevel string,
		mode string,
		onText func(string),
		onThinking func(string),
		onTool func(id, title, status string),
	) (ACPTurnResult, error)
}

// TurnObserver receives optional lifecycle callbacks during AgentLoop or ACPLoop.
// Any nil field is treated as a no-op.
type TurnObserver struct {
	OnStatus        func(label string)
	OnTextDelta     func(text string)
	OnThinkingDelta func(text string)
	OnToolCall      func(toolCallID, input string)
	OnToolResult    func(toolCallID string, res CellResult)
	OnCompaction    func(res CompactionResult)
}

func (o *TurnObserver) status(label string) {
	if o != nil && o.OnStatus != nil {
		o.OnStatus(label)
	}
}

func (o *TurnObserver) textDelta(text string) {
	if o != nil && o.OnTextDelta != nil {
		o.OnTextDelta(text)
	}
}

func (o *TurnObserver) thinkingDelta(text string) {
	if o != nil && o.OnThinkingDelta != nil {
		o.OnThinkingDelta(text)
	}
}

func (o *TurnObserver) toolCall(id, input string) {
	if o != nil && o.OnToolCall != nil {
		o.OnToolCall(id, input)
	}
}

func (o *TurnObserver) toolResult(id string, res CellResult) {
	if o != nil && o.OnToolResult != nil {
		o.OnToolResult(id, res)
	}
}

func (o *TurnObserver) compaction(res CompactionResult) {
	if o != nil && o.OnCompaction != nil {
		o.OnCompaction(res)
	}
}
