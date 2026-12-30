package core

import (
	"context"
	"fmt"
	"strings"
)

const (
	// CharsPerToken is the conservative chars-per-token estimate used for compaction.
	CharsPerToken = 4
	// ImageTokenEstimate is the fixed token budget per inline image.
	ImageTokenEstimate = 1600
	// DefaultKeepRecentTokens is the default token budget retained verbatim after compaction.
	DefaultKeepRecentTokens = 32000

	minClearableToolChars   = 400
	clearedToolPlaceholder  = "[tool output cleared to free context]"
	compactionSummaryMarker = "[compaction-summary]"

	compactSystemPrompt = "You are a context summarization assistant. Your task is to read a conversation " +
		"between a user and an AI assistant, then produce a structured summary following " +
		"the exact format specified.\n\n" +
		"Do NOT continue the conversation. Do NOT respond to any questions in the " +
		"conversation. ONLY output the structured summary."

	summarizationPrompt = `The messages above are a conversation to summarize. Create a structured context checkpoint summary that another LLM will use to continue the work.

Use this EXACT format:

## Goal
[What is the user trying to accomplish?]

## Constraints & Preferences
- [Constraints or "(none)"]

## Progress
### Done
- [x] [Completed tasks/changes]

### In Progress
- [ ] [Current work]

### Blocked
- [Blockers, if any]

## Key Decisions
- **[Decision]**: [Brief rationale]

## Next Steps
1. [Ordered list of next steps]

## Critical Context
- [Exact file paths, function names, error messages, or "(none)"]`
)

// CompactionReason describes what a compaction pass did.
type CompactionReason string

const (
	CompactionNothingToDo        CompactionReason = "nothing-to-do"
	CompactionClearedToolResults CompactionReason = "cleared-tool-results"
	CompactionSummarized         CompactionReason = "summarized"
)

// CompactionResult reports the outcome of one compaction pass.
type CompactionResult struct {
	Messages              []Message
	Summarized            int
	Kept                  int
	Cleared               int
	Reason                CompactionReason
	EstimatedTokensBefore int
	EstimatedTokensAfter  int
}

// Changed reports whether the compaction modified the message list.
func (r CompactionResult) Changed() bool {
	return r.Reason != CompactionNothingToDo
}

// EstimateTextTokens estimates token count for text using CharsPerToken.
func EstimateTextTokens(text string) int {
	if text == "" {
		return 0
	}
	return (len(text) + CharsPerToken - 1) / CharsPerToken
}

// EstimateMessageTokens estimates token cost for one chat message.
func EstimateMessageTokens(msg Message) int {
	total := 4
	if len(msg.Parts) > 0 {
		for _, p := range msg.Parts {
			if p.Type == "image_url" {
				total += ImageTokenEstimate
			} else {
				total += EstimateTextTokens(p.Text)
			}
		}
	} else {
		total += EstimateTextTokens(msg.Content)
	}
	for _, tc := range msg.ToolCalls {
		total += EstimateTextTokens(tc.Function.Name)
		total += EstimateTextTokens(tc.Function.Arguments)
	}
	return total
}

// EstimateContextTokens estimates total tokens across messages.
func EstimateContextTokens(messages []Message) int {
	total := 0
	for _, m := range messages {
		total += EstimateMessageTokens(m)
	}
	return total
}

func keepBoundary(messages []Message, keepRecentTokens int) int {
	if len(messages) == 0 {
		return 0
	}
	total := 0
	idx := len(messages)
	for idx > 0 && total < keepRecentTokens {
		idx--
		total += EstimateMessageTokens(messages[idx])
	}
	if idx >= len(messages) {
		return len(messages) - 1
	}
	return idx
}

func findSafeSplitIndex(messages []Message, keepRecentTokens int) int {
	idx := keepBoundary(messages, keepRecentTokens)
	for idx > 0 && messages[idx].Role == RoleTool {
		idx--
	}
	if idx <= 0 {
		return 0
	}
	return idx
}

// ClearOldToolResults replaces long tool results older than the keep window
// with a short placeholder without mutating the input slice.
func ClearOldToolResults(messages []Message, keepRecentTokens int) ([]Message, int) {
	boundary := findSafeSplitIndex(messages, keepRecentTokens)
	if boundary <= 0 {
		return messages, 0
	}
	cleared := 0
	out := make([]Message, len(messages))
	for i, m := range messages {
		if i < boundary && m.Role == RoleTool && len(m.Parts) == 0 && len(m.Content) > minClearableToolChars {
			cp := m
			cp.Content = clearedToolPlaceholder
			out[i] = cp
			cleared++
		} else {
			out[i] = m
		}
	}
	return out, cleared
}

func stripReasoning(messages []Message) []Message {
	hasReasoning := false
	for _, m := range messages {
		if m.Reasoning != "" {
			hasReasoning = true
			break
		}
	}
	if !hasReasoning {
		return messages
	}
	out := make([]Message, len(messages))
	for i, m := range messages {
		m.Reasoning = ""
		out[i] = m
	}
	return out
}

func serializeForSummary(messages []Message) string {
	var lines []string
	truncate := func(s string, max int) string {
		r := []rune(s)
		if len(r) <= max {
			return s
		}
		return string(r[:max])
	}
	for _, m := range messages {
		if m.Role == RoleAssistant && len(m.ToolCalls) > 0 {
			calls := make([]string, 0, len(m.ToolCalls))
			for _, tc := range m.ToolCalls {
				calls = append(calls, fmt.Sprintf("%s(%s)", tc.Function.Name, truncate(tc.Function.Arguments, 400)))
			}
			lines = append(lines, "[assistant tool_calls]: "+strings.Join(calls, "; "))
			continue
		}
		text := m.TextContent()
		if m.Role == RoleTool {
			lines = append(lines, "[tool result]: "+truncate(text, 800))
		} else {
			lines = append(lines, fmt.Sprintf("[%s]: %s", m.Role, truncate(text, 1500)))
		}
	}
	return strings.Join(lines, "\n")
}

// CompactMessages frees context space by first clearing old tool results, and
// summarizing older history via provider only if still above budgetTokens (when > 0).
func CompactMessages(
	ctx context.Context,
	provider LLMProvider,
	model string,
	messages []Message,
	budgetTokens int,
	keepRecentTokens int,
) (CompactionResult, error) {
	if keepRecentTokens <= 0 {
		keepRecentTokens = DefaultKeepRecentTokens
	}
	msgs := stripReasoning(messages)
	before := EstimateContextTokens(msgs)
	clearedMsgs, cleared := ClearOldToolResults(msgs, keepRecentTokens)
	afterClear := EstimateContextTokens(clearedMsgs)

	clearedOnly := func() CompactionResult {
		reason := CompactionNothingToDo
		if cleared > 0 {
			reason = CompactionClearedToolResults
		}
		return CompactionResult{
			Messages:              clearedMsgs,
			Kept:                  len(clearedMsgs),
			Cleared:               cleared,
			Reason:                reason,
			EstimatedTokensBefore: before,
			EstimatedTokensAfter:  afterClear,
		}
	}

	if budgetTokens > 0 && afterClear <= budgetTokens {
		return clearedOnly(), nil
	}
	splitIdx := findSafeSplitIndex(clearedMsgs, keepRecentTokens)
	if splitIdx <= 0 || provider == nil {
		return clearedOnly(), nil
	}

	older := clearedMsgs[:splitIdx]
	recent := clearedMsgs[splitIdx:]
	summaryReq := CompletionRequest{
		Model: model,
		Messages: []Message{
			TextMessage(RoleSystem, compactSystemPrompt),
			TextMessage(RoleUser, fmt.Sprintf("<conversation>\n%s\n</conversation>\n\n%s", serializeForSummary(older), summarizationPrompt)),
		},
	}
	resp, err := provider.Complete(ctx, summaryReq, nil)
	if err != nil {
		return clearedOnly(), err
	}
	summaryText := strings.TrimSpace(resp.Text)
	if summaryText == "" {
		return clearedOnly(), nil
	}

	header := TextMessage(RoleUser, fmt.Sprintf("%s\n\n%s", compactionSummaryMarker, summaryText))
	newMsgs := make([]Message, 0, 1+len(recent))
	newMsgs = append(newMsgs, header)
	newMsgs = append(newMsgs, recent...)
	return CompactionResult{
		Messages:              newMsgs,
		Summarized:            len(older),
		Kept:                  len(recent),
		Cleared:               cleared,
		Reason:                CompactionSummarized,
		EstimatedTokensBefore: before,
		EstimatedTokensAfter:  EstimateContextTokens(newMsgs),
	}, nil
}
