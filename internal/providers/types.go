package providers

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"
)

// Message roles used in chat completion requests.
const (
	RoleSystem    = "system"
	RoleUser      = "user"
	RoleAssistant = "assistant"
	RoleTool      = "tool"
)

// ImageURL represents an image_url content part payload.
type ImageURL struct {
	URL    string `json:"url"`
	Detail string `json:"detail,omitempty"`
}

// ContentPart represents a structured content part in a multimodal message.
type ContentPart struct {
	Type     string         `json:"type"`
	Text     string         `json:"text,omitempty"`
	ImageURL *ImageURL      `json:"image_url,omitempty"`
	Raw      map[string]any `json:"-"`
}

// MarshalJSON encodes ContentPart using Raw when present, otherwise structured fields.
func (p ContentPart) MarshalJSON() ([]byte, error) {
	if len(p.Raw) > 0 {
		return json.Marshal(p.Raw)
	}
	type alias ContentPart
	return json.Marshal(alias(p))
}

// ToolCallFunction carries the function name and JSON-encoded arguments.
type ToolCallFunction struct {
	Name      string `json:"name"`
	Arguments string `json:"arguments"`
}

// ToolCall represents a single assistant tool invocation.
type ToolCall struct {
	ID               string           `json:"id"`
	Type             string           `json:"type"`
	Function         ToolCallFunction `json:"function"`
	ThoughtSignature string           `json:"thought_signature,omitempty"`
}

// ToolFunctionSchema describes a callable tool's name, description, and JSON Schema.
type ToolFunctionSchema struct {
	Name        string `json:"name"`
	Description string `json:"description,omitempty"`
	Parameters  any    `json:"parameters,omitempty"`
}

// ToolDef is an OpenAI-compatible tool definition.
type ToolDef struct {
	Type     string             `json:"type"`
	Function ToolFunctionSchema `json:"function"`
}

// Message is a single chat message shared across providers and the agent loop.
type Message struct {
	Role             string           `json:"role"`
	Content          string           `json:"content,omitempty"`
	Parts            []ContentPart    `json:"-"`
	ToolCalls        []ToolCall       `json:"tool_calls,omitempty"`
	ToolCallID       string           `json:"tool_call_id,omitempty"`
	Reasoning        string           `json:"-"`
	ReasoningContent string           `json:"reasoning_content,omitempty"`
	ReasoningDetails []map[string]any `json:"reasoning_details,omitempty"`
}

// MarshalJSON serializes Message in OpenAI-compatible wire format.
func (m Message) MarshalJSON() ([]byte, error) {
	obj := map[string]any{
		"role": m.Role,
	}
	if len(m.Parts) > 0 {
		obj["content"] = m.Parts
	} else if m.Content != "" || len(m.ToolCalls) == 0 {
		obj["content"] = m.Content
	}
	if len(m.ToolCalls) > 0 {
		tcs := make([]ToolCall, len(m.ToolCalls))
		for i, tc := range m.ToolCalls {
			if tc.Type == "" {
				tc.Type = "function"
			}
			tcs[i] = tc
		}
		obj["tool_calls"] = tcs
	}
	if m.ToolCallID != "" {
		obj["tool_call_id"] = m.ToolCallID
	}
	if m.ReasoningContent != "" {
		obj["reasoning_content"] = m.ReasoningContent
	}
	if len(m.ReasoningDetails) > 0 {
		obj["reasoning_details"] = m.ReasoningDetails
	}
	return json.Marshal(obj)
}

// Usage captures token accounting and optional USD cost for a completion.
type Usage struct {
	InputTokens  int      `json:"input_tokens"`
	OutputTokens int      `json:"output_tokens"`
	CachedTokens int      `json:"cached_tokens,omitempty"`
	CostUSD      *float64 `json:"cost_usd,omitempty"`
}

// ToolCallDelta is a single streamed fragment of a tool call.
type ToolCallDelta struct {
	Index            int
	ID               string
	Name             string
	ArgumentsDelta   string
	ThoughtSignature string
}

// StreamDelta represents one incremental event emitted during SSE streaming.
type StreamDelta struct {
	Text             string
	Reasoning        string
	ReasoningContent string
	ReasoningDetails []map[string]any
	ToolCall         *ToolCallDelta
	Usage            *Usage
	FinishReason     string
}

// CompletionRequest holds parameters for a streaming or non-streaming completion.
type CompletionRequest struct {
	Model       string
	Messages    []Message
	Tools       []ToolDef
	Effort      string
	MaxTokens   int
	Temperature *float64
	Stream      bool
	Extra       map[string]any
}

// CompletionResponse is the assembled result of a completion or stream.
type CompletionResponse struct {
	Text             string
	ReasoningContent string
	ReasoningDetails []map[string]any
	ToolCalls        []ToolCall
	Usage            Usage
	FinishReason     string
}

// StreamHandler receives incremental StreamDelta events as they arrive.
// Returning a non-nil error aborts the stream and is returned to the caller.
type StreamHandler func(delta StreamDelta) error

// ProviderCapabilities describes optional wire features supported by a provider.
type ProviderCapabilities struct {
	ReasoningEffort     bool
	OpenRouterReasoning bool
	StreamOptions       bool
	Vision              bool
}

// Provider defines the interface implemented by LLM backends.
type Provider interface {
	Name() string
	Capabilities() ProviderCapabilities
	Stream(ctx context.Context, req CompletionRequest, handler StreamHandler) (*CompletionResponse, error)
	Complete(ctx context.Context, req CompletionRequest) (*CompletionResponse, error)
	ListModels(ctx context.Context) ([]string, error)
}

// APIError represents an HTTP or protocol error returned by an LLM provider.
type APIError struct {
	Provider   string
	StatusCode int
	Message    string
	RetryAfter time.Duration
}

func (e *APIError) Error() string {
	msg := strings.TrimSpace(e.Message)
	if len(msg) > 500 {
		msg = msg[:500] + "..."
	}
	if e.StatusCode > 0 {
		return fmt.Sprintf("provider %s: HTTP %d: %s", e.Provider, e.StatusCode, msg)
	}
	return fmt.Sprintf("provider %s: %s", e.Provider, msg)
}

// IsRetryable reports whether the error is transient (HTTP 429 or 5xx).
func (e *APIError) IsRetryable() bool {
	return e.StatusCode == 429 || (e.StatusCode >= 500 && e.StatusCode <= 599)
}
