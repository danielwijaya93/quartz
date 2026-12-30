package providers

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/danielwijaya93/quartz/internal/auth"
)

func TestOpenAIStreamTextReasoningToolCallsAndUsage(t *testing.T) {
	var capturedBody map[string]any
	var capturedAuth string

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/chat/completions" {
			http.NotFound(w, r)
			return
		}
		capturedAuth = r.Header.Get("Authorization")
		if err := json.NewDecoder(r.Body).Decode(&capturedBody); err != nil {
			t.Errorf("decode request: %v", err)
			http.Error(w, "bad request", 400)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		flusher, _ := w.(http.Flusher)

		events := []string{
			`{"choices":[{"delta":{"reasoning_content":"Let me "}}]}`,
			`{"choices":[{"delta":{"reasoning":"think."}}]}`,
			`{"choices":[{"delta":{"content":"Hello "}}]}`,
			`{"choices":[{"delta":{"content":"world!"}}]}`,
			`{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":{"name":"run_","arguments":"{\"cmd\":"}}]}}]}`,
			`{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\"echo hi\"}"}}]}}]}`,
			`{"choices":[{"delta":{"tool_calls":[{"index":1,"id":"call_2","function":{"name":"read","arguments":"{\"p\":\"a.go\"}"}}]}}]}`,
			`{"choices":[{"delta":{},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":120,"completion_tokens":45,"prompt_tokens_details":{"cached_tokens":40},"cost":0.0025}}`,
			`[DONE]`,
		}
		for _, ev := range events {
			fmt.Fprintf(w, "data: %s\n\n", ev)
			if flusher != nil {
				flusher.Flush()
			}
		}
	}))
	defer srv.Close()

	client := NewOpenAIClient(OpenAIConfig{
		Name:    "openai",
		APIKey:  "sk-test",
		BaseURL: srv.URL,
	})

	var (
		gotText      strings.Builder
		gotReasoning strings.Builder
		gotToolDelta int
		gotUsage     *Usage
	)
	resp, err := client.Stream(context.Background(), CompletionRequest{
		Model: "gpt-4.1",
		Messages: []Message{
			{Role: RoleUser, Content: "hi"},
		},
		Effort: "high",
	}, func(d StreamDelta) error {
		gotText.WriteString(d.Text)
		if d.ReasoningContent != "" {
			gotReasoning.WriteString(d.ReasoningContent)
		} else if d.Reasoning != "" {
			gotReasoning.WriteString(d.Reasoning)
		}
		if d.ToolCall != nil {
			gotToolDelta++
		}
		if d.Usage != nil {
			u := *d.Usage
			gotUsage = &u
		}
		return nil
	})
	if err != nil {
		t.Fatalf("Stream error: %v", err)
	}

	if capturedAuth != "Bearer sk-test" {
		t.Fatalf("unexpected Authorization header: %q", capturedAuth)
	}
	streamOpts, _ := capturedBody["stream_options"].(map[string]any)
	if streamOpts == nil || streamOpts["include_usage"] != true {
		t.Fatalf("expected stream_options.include_usage=true, got %#v", capturedBody["stream_options"])
	}
	if capturedBody["reasoning_effort"] != "high" {
		t.Fatalf("expected reasoning_effort=high, got %#v", capturedBody["reasoning_effort"])
	}

	if resp.Text != "Hello world!" || gotText.String() != "Hello world!" {
		t.Fatalf("unexpected text: resp=%q handler=%q", resp.Text, gotText.String())
	}
	if resp.ReasoningContent != "Let me think." || gotReasoning.String() != "Let me think." {
		t.Fatalf("unexpected reasoning: resp=%q handler=%q", resp.ReasoningContent, gotReasoning.String())
	}
	if gotToolDelta != 3 {
		t.Fatalf("expected 3 tool call deltas, got %d", gotToolDelta)
	}
	if len(resp.ToolCalls) != 2 {
		t.Fatalf("expected 2 assembled tool calls, got %d: %+v", len(resp.ToolCalls), resp.ToolCalls)
	}
	if resp.ToolCalls[0].ID != "call_1" || resp.ToolCalls[0].Function.Name != "run_" || resp.ToolCalls[0].Function.Arguments != `{"cmd":"echo hi"}` {
		t.Fatalf("unexpected tool call 0: %+v", resp.ToolCalls[0])
	}
	if resp.ToolCalls[1].ID != "call_2" || resp.ToolCalls[1].Function.Name != "read" || resp.ToolCalls[1].Function.Arguments != `{"p":"a.go"}` {
		t.Fatalf("unexpected tool call 1: %+v", resp.ToolCalls[1])
	}
	if resp.Usage.InputTokens != 120 || resp.Usage.OutputTokens != 45 || resp.Usage.CachedTokens != 40 {
		t.Fatalf("unexpected usage: %+v", resp.Usage)
	}
	if resp.Usage.CostUSD == nil || *resp.Usage.CostUSD != 0.0025 {
		t.Fatalf("unexpected cost: %v", resp.Usage.CostUSD)
	}
	if gotUsage == nil || gotUsage.OutputTokens != 45 {
		t.Fatalf("handler did not receive usage: %+v", gotUsage)
	}
	if resp.FinishReason != "tool_calls" {
		t.Fatalf("unexpected finish_reason: %q", resp.FinishReason)
	}
}

func TestOpenRouterReasoningPayload(t *testing.T) {
	var body map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewDecoder(r.Body).Decode(&body)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"ok"},"finish_reason":"stop"}]}`))
	}))
	defer srv.Close()

	caps := ProviderCapabilities{OpenRouterReasoning: true, StreamOptions: true}
	client := NewOpenAIClient(OpenAIConfig{
		Name:         "openrouter",
		APIKey:       "sk-or",
		BaseURL:      srv.URL,
		Capabilities: &caps,
	})
	resp, err := client.Complete(context.Background(), CompletionRequest{
		Model:    "anthropic/claude-sonnet-4",
		Messages: []Message{{Role: RoleUser, Content: "ping"}},
		Effort:   "medium",
	})
	if err != nil {
		t.Fatalf("Complete: %v", err)
	}
	if resp.Text != "ok" {
		t.Fatalf("unexpected text: %q", resp.Text)
	}
	reasoning, _ := body["reasoning"].(map[string]any)
	if reasoning == nil || reasoning["effort"] != "medium" {
		t.Fatalf("expected OpenRouter reasoning.effort=medium, got %#v", body["reasoning"])
	}
}

func TestOpenAIRetryOn429WithRetryAfter(t *testing.T) {
	var attempts atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := attempts.Add(1)
		if n < 3 {
			w.Header().Set("Retry-After", "0.02")
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write([]byte(`{"error":{"message":"rate limited"}}`))
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"recovered\"}}]}\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer srv.Close()

	client := NewOpenAIClient(OpenAIConfig{
		Name:           "openai",
		APIKey:         "sk-test",
		BaseURL:        srv.URL,
		MaxRetries:     3,
		InitialBackoff: 10 * time.Millisecond,
		MaxBackoff:     200 * time.Millisecond,
	})

	resp, err := client.Stream(context.Background(), CompletionRequest{
		Model:    "gpt-4.1",
		Messages: []Message{{Role: RoleUser, Content: "hi"}},
	}, nil)
	if err != nil {
		t.Fatalf("expected success after 429 retries, got: %v", err)
	}
	if resp.Text != "recovered" {
		t.Fatalf("unexpected text: %q", resp.Text)
	}
	if attempts.Load() != 3 {
		t.Fatalf("expected 3 attempts, got %d", attempts.Load())
	}
}

func TestOpenAIRetryRespectsContextCancel(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Retry-After", "10")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = w.Write([]byte(`{"error":"slow down"}`))
	}))
	defer srv.Close()

	client := NewOpenAIClient(OpenAIConfig{
		Name:       "openai",
		APIKey:     "sk-test",
		BaseURL:    srv.URL,
		MaxRetries: 3,
		MaxBackoff: 10 * time.Second,
	})

	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	_, err := client.Stream(ctx, CompletionRequest{
		Model:    "gpt-4.1",
		Messages: []Message{{Role: RoleUser, Content: "hi"}},
	}, nil)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("expected context.DeadlineExceeded, got %v", err)
	}
}

func TestOpenAICapabilityDowngradeStreamOptions(t *testing.T) {
	var attempts atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		if attempts.Add(1) == 1 {
			if _, ok := body["stream_options"]; !ok {
				t.Errorf("expected stream_options on first attempt")
			}
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"error":"unknown field stream_options"}`))
			return
		}
		if _, ok := body["stream_options"]; ok {
			t.Errorf("expected stream_options dropped after downgrade")
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"ok\"}}]}\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer srv.Close()

	client := NewOpenAIClient(OpenAIConfig{Name: "custom", APIKey: "sk-x", BaseURL: srv.URL})
	resp, err := client.Stream(context.Background(), CompletionRequest{
		Model:    "local",
		Messages: []Message{{Role: RoleUser, Content: "hi"}},
	}, nil)
	if err != nil {
		t.Fatalf("Stream failed: %v", err)
	}
	if resp.Text != "ok" {
		t.Fatalf("unexpected text: %q", resp.Text)
	}
	if client.Capabilities().StreamOptions {
		t.Fatal("expected StreamOptions capability downgraded to false")
	}
}

func TestRegistryResolve(t *testing.T) {
	dir := t.TempDir()
	store := auth.NewStore(filepath.Join(dir, "auth.json"))
	if err := store.Set("openrouter", auth.Credentials{APIKey: "sk-or-123"}); err != nil {
		t.Fatalf("Set: %v", err)
	}

	settings := auth.Settings{
		DefaultProvider: "openrouter",
		DefaultModel:    "anthropic/claude-sonnet-4",
		DefaultEffort:   "high",
		CustomProviders: map[string]auth.CustomProvider{
			"my-llm": {
				BaseURL:      "http://127.0.0.1:9000/v1",
				APIKey:       "sk-local",
				DefaultModel: "qwen3",
			},
		},
	}
	reg := NewRegistry(settings, store)

	prov, model, err := reg.Resolve("", "")
	if err != nil {
		t.Fatalf("Resolve default: %v", err)
	}
	if prov.Name() != "openrouter" || model != "anthropic/claude-sonnet-4" {
		t.Fatalf("got (%q, %q)", prov.Name(), model)
	}
	if reg.ResolveEffort("", "") != "high" {
		t.Fatalf("expected effort high")
	}
	if reg.ResolveContextTokens("openrouter", "anthropic/claude-sonnet-4") != 200_000 {
		t.Fatalf("unexpected context tokens")
	}

	customProv, customModel, err := reg.Resolve("my-llm", "")
	if err != nil {
		t.Fatalf("Resolve custom: %v", err)
	}
	if customProv.Name() != "my-llm" || customModel != "qwen3" {
		t.Fatalf("got (%q, %q)", customProv.Name(), customModel)
	}
}

func TestStreamParallelToolCallIDChange(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w,
			"data: {\"choices\":[{\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"call_1\",\"function\":{\"name\":\"foo\",\"arguments\":\"{\\\"a\\\":1}\"}}]}}]}\n\n"+
				"data: {\"choices\":[{\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"call_2\",\"function\":{\"name\":\"bar\",\"arguments\":\"{\\\"b\\\":2}\"}}]}}]}\n\n"+
				"data: [DONE]\n\n",
		)
	}))
	defer srv.Close()

	c := NewOpenAIClient(OpenAIConfig{Name: "openai", BaseURL: srv.URL, APIKey: "sk"})
	res, err := c.Stream(context.Background(), CompletionRequest{
		Model:    "gpt-4.1",
		Messages: []Message{{Role: RoleUser, Content: "hi"}},
	}, nil)
	if err != nil {
		t.Fatalf("Stream: %v", err)
	}
	if len(res.ToolCalls) != 2 {
		t.Fatalf("expected 2 tool calls when ID changed on same index, got %d: %+v", len(res.ToolCalls), res.ToolCalls)
	}
	if res.ToolCalls[0].ID != "call_1" || res.ToolCalls[0].Function.Name != "foo" {
		t.Fatalf("unexpected first tool call: %+v", res.ToolCalls[0])
	}
	if res.ToolCalls[1].ID != "call_2" || res.ToolCalls[1].Function.Name != "bar" {
		t.Fatalf("unexpected second tool call: %+v", res.ToolCalls[1])
	}
}

func TestReasoningModelMaxCompletionTokens(t *testing.T) {
	var sawBody map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewDecoder(r.Body).Decode(&sawBody)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"choices": []map[string]any{
				{"finish_reason": "stop", "message": map[string]any{"content": "ok"}},
			},
		})
	}))
	defer srv.Close()

	c := NewOpenAIClient(OpenAIConfig{Name: "openai", BaseURL: srv.URL, APIKey: "sk"})
	if _, err := c.Complete(context.Background(), CompletionRequest{
		Model:     "o4-mini",
		Messages:  []Message{{Role: RoleUser, Content: "hi"}},
		MaxTokens: 512,
	}); err != nil {
		t.Fatalf("Complete o4-mini: %v", err)
	}
	if _, hasOld := sawBody["max_tokens"]; hasOld {
		t.Fatalf("did not expect max_tokens for o4-mini: %+v", sawBody)
	}
	if sawBody["max_completion_tokens"] != float64(512) {
		t.Fatalf("expected max_completion_tokens=512, got %+v", sawBody)
	}
}

func TestCompleteUsesCoerceErrorStatus(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"error": map[string]any{"code": 429, "message": "rate limited"},
		})
	}))
	defer srv.Close()

	c := NewOpenAIClient(OpenAIConfig{Name: "openai", BaseURL: srv.URL, APIKey: "sk", MaxRetries: -1})
	_, err := c.Complete(context.Background(), CompletionRequest{
		Model:    "gpt-4.1",
		Messages: []Message{{Role: RoleUser, Content: "hi"}},
	})
	var apiErr *APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("expected *APIError, got %T (%v)", err, err)
	}
	if apiErr.StatusCode != 429 {
		t.Fatalf("expected StatusCode=429 from coerceErrorStatus, got %d", apiErr.StatusCode)
	}
}

func TestRegistryResolveFallbackDefaultProvider(t *testing.T) {
	reg := NewRegistry(auth.Settings{DefaultProvider: "deepseek"}, nil)
	if got := reg.ResolveEffort("", ""); got != "high" {
		t.Fatalf("expected deepseek default effort 'high', got %q", got)
	}
	if got := reg.ResolveContextTokens("unknown-provider", "unknown-model"); got != DefaultContextTokens {
		t.Fatalf("expected default context tokens, got %d", got)
	}
	reg2 := NewRegistry(auth.Settings{DefaultProvider: "opencode-go"}, nil)
	if got := reg2.ResolveContextTokens("", "unknown-model"); got != 1_000_000 {
		t.Fatalf("expected opencode-go default context tokens 1000000, got %d", got)
	}
}
