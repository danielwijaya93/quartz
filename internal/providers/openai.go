package providers

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	defaultOpenAIBaseURL  = "https://api.openai.com/v1"
	defaultMaxRetries     = 3
	defaultInitialBackoff = 250 * time.Millisecond
	defaultMaxBackoff     = 10 * time.Second
	maxErrorBodyBytes     = 64 * 1024
	maxScannerLineBytes   = 8 * 1024 * 1024
	defaultSSEIdleTimeout = 120 * time.Second
)

// OpenAIConfig configures an OpenAI-compatible Chat Completions client.
type OpenAIConfig struct {
	Name           string
	APIKey         string
	BaseURL        string
	HTTPClient     *http.Client
	ExtraHeaders   map[string]string
	Capabilities   *ProviderCapabilities
	MaxRetries     int
	InitialBackoff time.Duration
	MaxBackoff     time.Duration
}

// OpenAIClient implements Provider against any OpenAI-compatible Chat Completions API
// (OpenRouter, OpenAI, DeepSeek, OpenCode Go, or custom base_url endpoints).
type OpenAIClient struct {
	name           string
	apiKey         string
	baseURL        string
	httpClient     *http.Client
	extraHeaders   map[string]string
	maxRetries     int
	initialBackoff time.Duration
	maxBackoff     time.Duration

	capMu sync.RWMutex
	caps  ProviderCapabilities
}

// NewOpenAIClient creates a new OpenAI-compatible client.
func NewOpenAIClient(cfg OpenAIConfig) *OpenAIClient {
	baseURL := strings.TrimRight(strings.TrimSpace(cfg.BaseURL), "/")
	if baseURL == "" {
		baseURL = defaultOpenAIBaseURL
	}
	name := strings.TrimSpace(cfg.Name)
	if name == "" {
		if strings.Contains(strings.ToLower(baseURL), "openrouter.ai") {
			name = "openrouter"
		} else {
			name = "openai"
		}
	}
	client := cfg.HTTPClient
	if client == nil {
		tr := http.DefaultTransport.(*http.Transport).Clone()
		tr.ResponseHeaderTimeout = 60 * time.Second
		client = &http.Client{
			Transport: tr,
			Timeout:   0, // streaming requests are bounded by context cancellation + SSE idle timeout
		}
	}
	caps := ProviderCapabilities{
		ReasoningEffort:     true,
		OpenRouterReasoning: strings.Contains(strings.ToLower(baseURL), "openrouter.ai") || strings.EqualFold(name, "openrouter"),
		StreamOptions:       true,
		Vision:              true,
	}
	if cfg.Capabilities != nil {
		caps = *cfg.Capabilities
	}
	maxRetries := cfg.MaxRetries
	if maxRetries == 0 {
		maxRetries = defaultMaxRetries
	} else if maxRetries < 0 {
		maxRetries = 0
	}
	initialBackoff := cfg.InitialBackoff
	if initialBackoff <= 0 {
		initialBackoff = defaultInitialBackoff
	}
	maxBackoff := cfg.MaxBackoff
	if maxBackoff <= 0 {
		maxBackoff = defaultMaxBackoff
	}
	headers := make(map[string]string, len(cfg.ExtraHeaders))
	for k, v := range cfg.ExtraHeaders {
		headers[k] = v
	}
	return &OpenAIClient{
		name:           name,
		apiKey:         cfg.APIKey,
		baseURL:        baseURL,
		httpClient:     client,
		extraHeaders:   headers,
		maxRetries:     maxRetries,
		initialBackoff: initialBackoff,
		maxBackoff:     maxBackoff,
		caps:           caps,
	}
}

// Name returns the provider identifier.
func (c *OpenAIClient) Name() string {
	return c.name
}

// BaseURL returns the normalized base URL.
func (c *OpenAIClient) BaseURL() string {
	return c.baseURL
}

// Capabilities returns the client's current effective capabilities.
func (c *OpenAIClient) Capabilities() ProviderCapabilities {
	c.capMu.RLock()
	defer c.capMu.RUnlock()
	return c.caps
}

func (c *OpenAIClient) buildBody(req CompletionRequest, stream bool, useMaxCompletionTokens bool) (map[string]any, ProviderCapabilities) {
	caps := c.Capabilities()
	body := map[string]any{
		"model":    req.Model,
		"messages": req.Messages,
		"stream":   stream,
	}
	if len(req.Tools) > 0 {
		tools := make([]ToolDef, len(req.Tools))
		for i, t := range req.Tools {
			if t.Type == "" {
				t.Type = "function"
			}
			tools[i] = t
		}
		body["tools"] = tools
	}
	if stream && caps.StreamOptions {
		body["stream_options"] = map[string]any{"include_usage": true}
	}
	if effort := strings.TrimSpace(req.Effort); effort != "" {
		if caps.OpenRouterReasoning {
			body["reasoning"] = map[string]any{"effort": effort}
		} else if caps.ReasoningEffort {
			body["reasoning_effort"] = effort
		}
	}
	if req.MaxTokens > 0 {
		if useMaxCompletionTokens || isReasoningMaxCompletionModel(req.Model) {
			body["max_completion_tokens"] = req.MaxTokens
		} else {
			body["max_tokens"] = req.MaxTokens
		}
	}
	if req.Temperature != nil {
		body["temperature"] = *req.Temperature
	}
	for k, v := range req.Extra {
		body[k] = v
	}
	return body, caps
}

func isReasoningMaxCompletionModel(model string) bool {
	m := strings.ToLower(strings.TrimSpace(model))
	if idx := strings.LastIndexByte(m, '/'); idx >= 0 {
		m = m[idx+1:]
	}
	return m == "o3" || strings.HasPrefix(m, "o3-") || m == "o4-mini" || strings.HasPrefix(m, "o4-mini-") || m == "o1" || strings.HasPrefix(m, "o1-")
}

func (c *OpenAIClient) maybeDowngrade(statusCode int, errText string, body map[string]any) bool {
	if statusCode != http.StatusBadRequest {
		return false
	}
	lower := strings.ToLower(errText)
	c.capMu.Lock()
	defer c.capMu.Unlock()
	changed := false
	if _, has := body["stream_options"]; has && strings.Contains(lower, "stream_options") && c.caps.StreamOptions {
		c.caps.StreamOptions = false
		changed = true
	}
	if _, has := body["reasoning_effort"]; has && strings.Contains(lower, "reasoning_effort") && c.caps.ReasoningEffort {
		c.caps.ReasoningEffort = false
		changed = true
	}
	if _, has := body["reasoning"]; has && strings.Contains(lower, "reasoning") && c.caps.OpenRouterReasoning {
		c.caps.OpenRouterReasoning = false
		changed = true
	}
	return changed
}

func (c *OpenAIClient) doPostWithRetry(ctx context.Context, req CompletionRequest, stream bool) (*http.Response, error) {
	url := c.baseURL + "/chat/completions"
	downgrades := 0
	attempt := 0
	useMaxCompletionTokens := false

	for {
		body, _ := c.buildBody(req, stream, useMaxCompletionTokens)
		payload, err := json.Marshal(body)
		if err != nil {
			return nil, fmt.Errorf("provider %s: marshal request: %w", c.name, err)
		}

		httpReq, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(payload))
		if err != nil {
			return nil, fmt.Errorf("provider %s: build request: %w", c.name, err)
		}
		httpReq.Header.Set("Content-Type", "application/json")
		if stream {
			httpReq.Header.Set("Accept", "text/event-stream")
		}
		if c.apiKey != "" {
			httpReq.Header.Set("Authorization", "Bearer "+c.apiKey)
		}
		for k, v := range c.extraHeaders {
			httpReq.Header.Set(k, v)
		}

		resp, err := c.httpClient.Do(httpReq)
		if err != nil {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			if attempt < c.maxRetries {
				delay := c.backoffDuration(attempt, 0)
				attempt++
				if err := sleepWithContext(ctx, delay); err != nil {
					return nil, err
				}
				continue
			}
			return nil, &APIError{Provider: c.name, Message: err.Error()}
		}

		if resp.StatusCode < 400 {
			return resp, nil
		}

		errBytes, _ := io.ReadAll(io.LimitReader(resp.Body, maxErrorBodyBytes))
		_ = resp.Body.Close()
		errText := string(errBytes)

		if downgrades < 4 {
			if resp.StatusCode == http.StatusBadRequest && !useMaxCompletionTokens {
				if _, hasMax := body["max_tokens"]; hasMax && strings.Contains(strings.ToLower(errText), "max_completion_tokens") {
					useMaxCompletionTokens = true
					downgrades++
					continue
				}
			}
			if c.maybeDowngrade(resp.StatusCode, errText, body) {
				downgrades++
				continue
			}
		}

		retryAfter := parseRetryAfter(resp.Header.Get("Retry-After"))
		apiErr := &APIError{
			Provider:   c.name,
			StatusCode: resp.StatusCode,
			Message:    errText,
			RetryAfter: retryAfter,
		}
		if apiErr.IsRetryable() && attempt < c.maxRetries {
			delay := c.backoffDuration(attempt, retryAfter)
			attempt++
			if err := sleepWithContext(ctx, delay); err != nil {
				return nil, err
			}
			continue
		}
		return nil, apiErr
	}
}

func (c *OpenAIClient) backoffDuration(attempt int, retryAfter time.Duration) time.Duration {
	if retryAfter > 0 {
		if retryAfter > c.maxBackoff {
			return c.maxBackoff
		}
		return retryAfter
	}
	d := c.initialBackoff
	for i := 0; i < attempt; i++ {
		d *= 2
		if d >= c.maxBackoff {
			return c.maxBackoff
		}
	}
	return d
}

func parseRetryAfter(raw string) time.Duration {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return 0
	}
	if secs, err := strconv.ParseFloat(raw, 64); err == nil && secs > 0 {
		return time.Duration(secs * float64(time.Second))
	}
	if t, err := http.ParseTime(raw); err == nil {
		if d := time.Until(t); d > 0 {
			return d
		}
	}
	return 0
}

func sleepWithContext(ctx context.Context, d time.Duration) error {
	if d <= 0 {
		return ctx.Err()
	}
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return nil
	}
}

// Stream executes a streaming Chat Completions request, invoking handler for each
// StreamDelta and returning the fully assembled CompletionResponse.
func (c *OpenAIClient) Stream(ctx context.Context, req CompletionRequest, handler StreamHandler) (*CompletionResponse, error) {
	resp, err := c.doPostWithRetry(ctx, req, true)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	return c.consumeSSE(ctx, resp.Body, handler)
}

type toolCallBuilder struct {
	index            int
	id               string
	name             strings.Builder
	args             strings.Builder
	thoughtSignature string
}

func (c *OpenAIClient) consumeSSE(ctx context.Context, r io.Reader, handler StreamHandler) (*CompletionResponse, error) {
	type scanMsg struct {
		line string
		err  error
		ok   bool
	}
	lineCh := make(chan scanMsg, 16)
	scanDone := make(chan struct{})
	go func() {
		defer close(lineCh)
		scanner := bufio.NewScanner(r)
		scanner.Buffer(make([]byte, 64*1024), maxScannerLineBytes)
		for scanner.Scan() {
			select {
			case lineCh <- scanMsg{line: scanner.Text(), ok: true}:
			case <-scanDone:
				return
			}
		}
		select {
		case lineCh <- scanMsg{err: scanner.Err(), ok: false}:
		case <-scanDone:
		}
	}()
	defer close(scanDone)

	var (
		textBuf      strings.Builder
		reasoningBuf strings.Builder
		details      []map[string]any
		tcBuilders   []*toolCallBuilder
		tcByIndex    = make(map[int]*toolCallBuilder)
		usage        Usage
		finishReason string
		dataLines    []string
	)

	emit := func(delta StreamDelta) error {
		if delta.Text != "" {
			textBuf.WriteString(delta.Text)
		}
		if delta.ReasoningContent != "" {
			reasoningBuf.WriteString(delta.ReasoningContent)
		} else if delta.Reasoning != "" {
			reasoningBuf.WriteString(delta.Reasoning)
		}
		if len(delta.ReasoningDetails) > 0 {
			details = append(details, delta.ReasoningDetails...)
		}
		if delta.ToolCall != nil {
			b, ok := tcByIndex[delta.ToolCall.Index]
			if !ok || (delta.ToolCall.ID != "" && b.id != "" && b.id != delta.ToolCall.ID) {
				b = &toolCallBuilder{index: delta.ToolCall.Index}
				tcBuilders = append(tcBuilders, b)
				tcByIndex[delta.ToolCall.Index] = b
			}
			if delta.ToolCall.ID != "" {
				b.id = delta.ToolCall.ID
			}
			if delta.ToolCall.Name != "" {
				b.name.WriteString(delta.ToolCall.Name)
			}
			if delta.ToolCall.ArgumentsDelta != "" {
				b.args.WriteString(delta.ToolCall.ArgumentsDelta)
			}
			if delta.ToolCall.ThoughtSignature != "" {
				b.thoughtSignature = delta.ToolCall.ThoughtSignature
			}
		}
		if delta.Usage != nil {
			usage = *delta.Usage
		}
		if delta.FinishReason != "" {
			finishReason = delta.FinishReason
		}
		if handler != nil {
			return handler(delta)
		}
		return nil
	}

	flush := func() (done bool, err error) {
		if len(dataLines) == 0 {
			return false, nil
		}
		raw := strings.TrimSpace(strings.Join(dataLines, "\n"))
		dataLines = dataLines[:0]
		if raw == "" {
			return false, nil
		}
		if raw == "[DONE]" {
			return true, nil
		}
		deltas, err := c.parseSSEPayload(raw)
		if err != nil {
			return false, err
		}
		for _, d := range deltas {
			if err := emit(d); err != nil {
				return false, err
			}
		}
		return false, nil
	}

	idleTimer := time.NewTimer(defaultSSEIdleTimeout)
	defer idleTimer.Stop()

	for {
		var msg scanMsg
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-idleTimer.C:
			return nil, fmt.Errorf("provider %s: SSE stream idle timeout after %s", c.name, defaultSSEIdleTimeout)
		case m, open := <-lineCh:
			if !open {
				goto doneReading
			}
			msg = m
		}
		if !idleTimer.Stop() {
			select {
			case <-idleTimer.C:
			default:
			}
		}
		idleTimer.Reset(defaultSSEIdleTimeout)

		if !msg.ok {
			if msg.err != nil {
				if ctx.Err() != nil {
					return nil, ctx.Err()
				}
				return nil, fmt.Errorf("provider %s: read SSE stream: %w", c.name, msg.err)
			}
			break
		}
		line := strings.TrimRight(msg.line, "\r")
		if line == "" {
			done, err := flush()
			if err != nil {
				return nil, err
			}
			if done {
				break
			}
			continue
		}
		if strings.HasPrefix(line, ":") {
			continue
		}
		if strings.HasPrefix(line, "data:") {
			val := line[5:]
			if strings.HasPrefix(val, " ") {
				val = val[1:]
			}
			dataLines = append(dataLines, val)
		}
	}

doneReading:
	if len(dataLines) > 0 {
		if _, err := flush(); err != nil {
			return nil, err
		}
	}

	sort.SliceStable(tcBuilders, func(i, j int) bool {
		return tcBuilders[i].index < tcBuilders[j].index
	})
	toolCalls := make([]ToolCall, 0, len(tcBuilders))
	for _, b := range tcBuilders {
		toolCalls = append(toolCalls, ToolCall{
			ID:   b.id,
			Type: "function",
			Function: ToolCallFunction{
				Name:      b.name.String(),
				Arguments: b.args.String(),
			},
			ThoughtSignature: b.thoughtSignature,
		})
	}

	return &CompletionResponse{
		Text:             textBuf.String(),
		ReasoningContent: reasoningBuf.String(),
		ReasoningDetails: details,
		ToolCalls:        toolCalls,
		Usage:            usage,
		FinishReason:     finishReason,
	}, nil
}

type ssePayload struct {
	Error   json.RawMessage `json:"error"`
	Usage   json.RawMessage `json:"usage"`
	Choices []struct {
		FinishReason string `json:"finish_reason"`
		Delta        struct {
			Content          string           `json:"content"`
			Reasoning        string           `json:"reasoning"`
			ReasoningContent string           `json:"reasoning_content"`
			ReasoningDetails []map[string]any `json:"reasoning_details"`
			ToolCalls        []struct {
				Index            int    `json:"index"`
				ID               string `json:"id"`
				ThoughtSignature string `json:"thought_signature"`
				Function         struct {
					Name      string `json:"name"`
					Arguments string `json:"arguments"`
				} `json:"function"`
			} `json:"tool_calls"`
		} `json:"delta"`
	} `json:"choices"`
}

func (c *OpenAIClient) parseSSEPayload(raw string) ([]StreamDelta, error) {
	var p ssePayload
	if err := json.Unmarshal([]byte(raw), &p); err != nil {
		return nil, &APIError{Provider: c.name, Message: "malformed SSE payload: " + raw}
	}
	if len(p.Error) > 0 && string(bytes.TrimSpace(p.Error)) != "null" {
		status := 500
		var errObj map[string]any
		if json.Unmarshal(p.Error, &errObj) == nil {
			status = coerceErrorStatus(errObj)
		}
		return nil, &APIError{
			Provider:   c.name,
			StatusCode: status,
			Message:    string(p.Error),
		}
	}

	var deltas []StreamDelta
	if u := parseUsage(p.Usage); u != nil {
		deltas = append(deltas, StreamDelta{Usage: u})
	}
	if len(p.Choices) == 0 {
		return deltas, nil
	}
	ch := p.Choices[0]
	d := ch.Delta

	if d.ReasoningContent != "" {
		deltas = append(deltas, StreamDelta{ReasoningContent: d.ReasoningContent})
	} else if d.Reasoning != "" {
		deltas = append(deltas, StreamDelta{Reasoning: d.Reasoning})
	}
	if len(d.ReasoningDetails) > 0 {
		deltas = append(deltas, StreamDelta{ReasoningDetails: d.ReasoningDetails})
	}
	if d.Content != "" {
		deltas = append(deltas, StreamDelta{Text: d.Content})
	}
	for _, tc := range d.ToolCalls {
		deltas = append(deltas, StreamDelta{
			ToolCall: &ToolCallDelta{
				Index:            tc.Index,
				ID:               tc.ID,
				Name:             tc.Function.Name,
				ArgumentsDelta:   tc.Function.Arguments,
				ThoughtSignature: tc.ThoughtSignature,
			},
		})
	}
	if ch.FinishReason != "" {
		deltas = append(deltas, StreamDelta{FinishReason: ch.FinishReason})
	}
	return deltas, nil
}

// Complete executes a non-streaming Chat Completions request.
func (c *OpenAIClient) Complete(ctx context.Context, req CompletionRequest) (*CompletionResponse, error) {
	resp, err := c.doPostWithRetry(ctx, req, false)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(io.LimitReader(resp.Body, maxScannerLineBytes))
	if err != nil {
		return nil, fmt.Errorf("provider %s: read response: %w", c.name, err)
	}

	var parsed struct {
		Error   json.RawMessage `json:"error"`
		Usage   json.RawMessage `json:"usage"`
		Choices []struct {
			FinishReason string `json:"finish_reason"`
			Message      struct {
				Content          string           `json:"content"`
				Reasoning        string           `json:"reasoning"`
				ReasoningContent string           `json:"reasoning_content"`
				ReasoningDetails []map[string]any `json:"reasoning_details"`
				ToolCalls        []ToolCall       `json:"tool_calls"`
			} `json:"message"`
		} `json:"choices"`
	}
	if err := json.Unmarshal(body, &parsed); err != nil {
		return nil, fmt.Errorf("provider %s: invalid JSON response: %w", c.name, err)
	}
	if len(parsed.Error) > 0 && string(bytes.TrimSpace(parsed.Error)) != "null" {
		status := 500
		var errObj map[string]any
		if json.Unmarshal(parsed.Error, &errObj) == nil {
			status = coerceErrorStatus(errObj)
		}
		return nil, &APIError{Provider: c.name, StatusCode: status, Message: string(parsed.Error)}
	}
	out := &CompletionResponse{}
	if u := parseUsage(parsed.Usage); u != nil {
		out.Usage = *u
	}
	if len(parsed.Choices) > 0 {
		ch := parsed.Choices[0]
		out.Text = ch.Message.Content
		out.FinishReason = ch.FinishReason
		if ch.Message.ReasoningContent != "" {
			out.ReasoningContent = ch.Message.ReasoningContent
		} else {
			out.ReasoningContent = ch.Message.Reasoning
		}
		out.ReasoningDetails = ch.Message.ReasoningDetails
		out.ToolCalls = ch.Message.ToolCalls
	}
	return out, nil
}

// ListModels queries GET /models and returns the advertised model IDs.
func (c *OpenAIClient) ListModels(ctx context.Context) ([]string, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.baseURL+"/models", nil)
	if err != nil {
		return nil, err
	}
	if c.apiKey != "" {
		req.Header.Set("Authorization", "Bearer "+c.apiKey)
	}
	for k, v := range c.extraHeaders {
		req.Header.Set(k, v)
	}
	resp, err := c.httpClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		errBytes, _ := io.ReadAll(io.LimitReader(resp.Body, maxErrorBodyBytes))
		return nil, &APIError{Provider: c.name, StatusCode: resp.StatusCode, Message: string(errBytes)}
	}
	var payload struct {
		Data []struct {
			ID string `json:"id"`
		} `json:"data"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, maxScannerLineBytes)).Decode(&payload); err != nil {
		return nil, err
	}
	ids := make([]string, 0, len(payload.Data))
	seen := make(map[string]struct{}, len(payload.Data))
	for _, item := range payload.Data {
		id := strings.TrimSpace(item.ID)
		if id == "" {
			continue
		}
		if _, ok := seen[id]; ok {
			continue
		}
		seen[id] = struct{}{}
		ids = append(ids, id)
	}
	sort.Strings(ids)
	return ids, nil
}

func parseUsage(raw json.RawMessage) *Usage {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return nil
	}
	var u struct {
		PromptTokens        int `json:"prompt_tokens"`
		CompletionTokens    int `json:"completion_tokens"`
		PromptCacheHitToken int `json:"prompt_cache_hit_tokens"`
		PromptTokensDetails *struct {
			CachedTokens int `json:"cached_tokens"`
		} `json:"prompt_tokens_details"`
		Cost *float64 `json:"cost"`
	}
	if err := json.Unmarshal(trimmed, &u); err != nil {
		return nil
	}
	cached := 0
	if u.PromptTokensDetails != nil {
		cached = u.PromptTokensDetails.CachedTokens
	}
	if cached == 0 {
		cached = u.PromptCacheHitToken
	}
	return &Usage{
		InputTokens:  u.PromptTokens,
		OutputTokens: u.CompletionTokens,
		CachedTokens: cached,
		CostUSD:      u.Cost,
	}
}

func coerceErrorStatus(errObj map[string]any) int {
	for _, key := range []string{"code", "status", "status_code"} {
		v, ok := errObj[key]
		if !ok || v == nil {
			continue
		}
		switch t := v.(type) {
		case float64:
			if t >= 100 && t <= 599 {
				return int(t)
			}
		case string:
			s := strings.TrimSpace(t)
			if n, err := strconv.Atoi(s); err == nil && n >= 100 && n <= 599 {
				return n
			}
			switch strings.ToLower(s) {
			case "rate_limit_exceeded", "too_many_requests":
				return 429
			case "invalid_api_key", "authentication_error", "unauthorized", "permission_denied":
				return 401
			}
		}
	}
	return 500
}

// IsAuthError reports whether err is an authentication/authorization error.
func IsAuthError(err error) bool {
	var apiErr *APIError
	if errors.As(err, &apiErr) {
		return apiErr.StatusCode == http.StatusUnauthorized || apiErr.StatusCode == http.StatusForbidden
	}
	return false
}
