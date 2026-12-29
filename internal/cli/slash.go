package cli

import (
	"context"
	"fmt"
	"strings"

	"github.com/danielwijaya93/quartz/internal/core"
)

// SlashContext holds the mutable session state shared between HandleSlashCommand
// and interactive callers such as internal/tui.
type SlashContext struct {
	Session       *core.Session
	Messages      []core.Message
	Provider      string
	Model         string
	Effort        string
	Cwd           string
	SessionsDir   string
	LLM           core.LLMProvider
	LastUsage     core.Usage
	OnModelChange func(provider, model string)
}

// HandleSlashCommand parses and executes a slash command against sctx.
// Non-slash input returns (false, "", false).
func HandleSlashCommand(line string, sctx *SlashContext) (handled bool, output string, shouldExit bool) {
	trimmed := strings.TrimSpace(line)
	if !strings.HasPrefix(trimmed, "/") {
		return false, "", false
	}
	if sctx == nil {
		sctx = &SlashContext{}
	}

	parts := strings.Fields(trimmed)
	cmd := strings.ToLower(parts[0])
	arg := strings.TrimSpace(strings.TrimPrefix(trimmed, parts[0]))

	switch cmd {
	case "/help", "/?":
		return true, helpText(), false

	case "/exit", "/quit":
		return true, "Goodbye.", true

	case "/model":
		if arg == "" {
			cur := formatModel(sctx.Provider, sctx.Model)
			return true, fmt.Sprintf("Current model: %s", cur), false
		}
		provider, model := sctx.Provider, arg
		if p, m, ok := strings.Cut(arg, "/"); ok && strings.TrimSpace(p) != "" && strings.TrimSpace(m) != "" {
			provider = strings.TrimSpace(p)
			model = strings.TrimSpace(m)
		}
		sctx.Provider = provider
		sctx.Model = model
		if sctx.Session != nil {
			_ = sctx.Session.SetModelConfig(provider, model, "")
		}
		if sctx.OnModelChange != nil {
			sctx.OnModelChange(provider, model)
		}
		return true, fmt.Sprintf("Model set to %s", formatModel(provider, model)), false

	case "/effort":
		if arg == "" {
			if sctx.Effort == "" {
				return true, "Current effort: (default)", false
			}
			return true, fmt.Sprintf("Current effort: %s", sctx.Effort), false
		}
		val := strings.ToLower(arg)
		if !isValidEffort(val) {
			return true, fmt.Sprintf("Invalid effort %q. Expected: low, medium, high, or max.", arg), false
		}
		sctx.Effort = val
		if sctx.Session != nil {
			_ = sctx.Session.SetModelConfig("", "", val)
		}
		return true, fmt.Sprintf("Effort set to %s", val), false

	case "/compact":
		if len(sctx.Messages) == 0 {
			return true, "Nothing to compact (no messages in session).", false
		}
		// Budget of 1 forces summarization when sctx.LLM is provided; otherwise clears old tool results.
		budget := 0
		if sctx.LLM != nil {
			budget = 1
		}
		res, err := core.CompactMessages(context.Background(), sctx.LLM, sctx.Model, sctx.Messages, budget, core.DefaultKeepRecentTokens)
		if err != nil {
			return true, fmt.Sprintf("Compact failed: %v", err), false
		}
		if !res.Changed() {
			return true, fmt.Sprintf("Nothing to compact (~%d tokens).", res.EstimatedTokensBefore), false
		}
		sctx.Messages = res.Messages
		if sctx.Session != nil {
			_ = sctx.Session.SaveMessages(sctx.Messages, true)
		}
		return true, fmt.Sprintf(
			"Compacted (%s): ~%d -> ~%d tokens (summarized %d, cleared %d, kept %d).",
			res.Reason,
			res.EstimatedTokensBefore,
			res.EstimatedTokensAfter,
			res.Summarized,
			res.Cleared,
			res.Kept,
		), false

	case "/clear":
		sctx.Messages = nil
		sctx.LastUsage = core.Usage{}
		return true, "Conversation cleared.", false

	case "/sessions":
		sums, err := listSessionSummaries(sctx.SessionsDir)
		if err != nil {
			return true, fmt.Sprintf("Error listing sessions: %v", err), false
		}
		if len(sums) == 0 {
			return true, "No sessions found.", false
		}
		var b strings.Builder
		b.WriteString("Sessions:\n")
		for _, s := range sums {
			label := s.Name
			if label == "" {
				label = s.Preview
			}
			if label != "" {
				fmt.Fprintf(&b, "  %s  %s  (%d msgs)  %s\n",
					s.ID, s.ModTime.UTC().Format("2006-01-02 15:04"), s.Messages, label)
			} else {
				fmt.Fprintf(&b, "  %s  %s  (%d msgs)\n",
					s.ID, s.ModTime.UTC().Format("2006-01-02 15:04"), s.Messages)
			}
		}
		return true, strings.TrimRight(b.String(), "\n"), false

	case "/status":
		sid := "(unsaved)"
		if sctx.Session != nil && sctx.Session.ID != "" {
			sid = sctx.Session.ID
		}
		effort := sctx.Effort
		if effort == "" {
			effort = "(default)"
		}
		cwd := sctx.Cwd
		if cwd == "" && sctx.Session != nil {
			cwd = sctx.Session.Cwd
		}
		estTokens := core.EstimateContextTokens(sctx.Messages)
		var b strings.Builder
		fmt.Fprintf(&b, "Session: %s\n", sid)
		fmt.Fprintf(&b, "Model: %s\n", formatModel(sctx.Provider, sctx.Model))
		fmt.Fprintf(&b, "Effort: %s\n", effort)
		if cwd != "" {
			fmt.Fprintf(&b, "CWD: %s\n", cwd)
		}
		fmt.Fprintf(&b, "Messages: %d (~%d tokens)\n", len(sctx.Messages), estTokens)
		fmt.Fprintf(&b, "Usage: in=%d out=%d cached=%d",
			sctx.LastUsage.InputTokens,
			sctx.LastUsage.OutputTokens,
			sctx.LastUsage.CachedTokens,
		)
		return true, b.String(), false

	default:
		return true, fmt.Sprintf("Unknown command: %s. Type /help for available commands.", parts[0]), false
	}
}

func formatModel(provider, model string) string {
	switch {
	case provider != "" && model != "":
		return provider + "/" + model
	case model != "":
		return model
	case provider != "":
		return provider
	default:
		return "(unset)"
	}
}

func helpText() string {
	return strings.TrimSpace(`Available commands:
  /help                      Show this help message
  /model [provider/model]    Show or switch the active provider/model
  /effort [low|medium|high|max]  Show or set reasoning effort
  /compact                   Compact conversation context
  /clear                     Clear the current conversation
  /sessions                  List saved sessions
  /status                    Show session status and token usage
  /exit, /quit               Exit Quartz`)
}
