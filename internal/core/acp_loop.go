package core

import (
	"context"
	"strings"
)

// MaxImageDataChars matches Python acp_loop.py's _MAX_IMAGE_DATA_CHARS (28 MiB base64).
const MaxImageDataChars = 28 * 1024 * 1024

// ACPLoopConfig configures a single direct-agent ACPLoop turn.
type ACPLoopConfig struct {
	Cwd      string
	Mode     string
	Observer *TurnObserver
}

// ExtractPromptBlocks extracts (plainText, ACPBlocks) from a user message,
// matching Python acp_loop.py's extract_prompt_blocks semantics:
//   - Plain string messages become a single text block (if non-empty).
//   - Multimodal messages join text parts with "\n", prepend that text block
//     at index 0 when non-empty, and append valid base64 data: image_url parts
//     up to MaxImageDataChars.
func ExtractPromptBlocks(msg Message) (string, []ACPBlock) {
	if len(msg.Parts) == 0 {
		if msg.Content == "" {
			return "", nil
		}
		return msg.Content, []ACPBlock{{Type: "text", Text: msg.Content}}
	}

	var textParts []string
	var blocks []ACPBlock
	for _, part := range msg.Parts {
		switch part.Type {
		case "text":
			if part.Text != "" {
				textParts = append(textParts, part.Text)
			}
		case "image_url":
			if blk, ok := imageBlockFromPart(part); ok {
				blocks = append(blocks, blk)
			}
		}
	}

	text := strings.Join(textParts, "\n")
	if text != "" {
		blocks = append([]ACPBlock{{Type: "text", Text: text}}, blocks...)
	}
	return text, blocks
}

func imageBlockFromPart(part ContentPart) (ACPBlock, bool) {
	if part.ImageURL == nil {
		return ACPBlock{}, false
	}
	url := part.ImageURL.URL
	if !strings.HasPrefix(url, "data:") || !strings.Contains(url, ";base64,") {
		return ACPBlock{}, false
	}
	header, data, ok := strings.Cut(url, ",")
	if !ok {
		return ACPBlock{}, false
	}
	if len(data) > MaxImageDataChars {
		return ACPBlock{}, false
	}
	mime := strings.TrimPrefix(header, "data:")
	mime = strings.TrimSuffix(mime, ";base64")
	if mime == "" {
		mime = "image/png"
	}
	return ACPBlock{
		Type:     "image",
		MimeType: mime,
		Data:     data,
	}, true
}

// ACPLoop forwards the latest user turn verbatim to a pinned ACP agent session
// via runner, streams updates into cfg.Observer, persists updated acp_session_id
// metadata and the assistant reply to session, and returns the final reply text.
//
// Model and thought level are restored from the session binding for prompt-cache
// stability. Mode is intentionally taken from cfg.Mode (live config) rather than
// restored from the session binding, matching Python acp_loop.py.
func ACPLoop(
	ctx context.Context,
	runner ACPRunner,
	session *Session,
	messages []Message,
	cfg ACPLoopConfig,
) (string, []Message, error) {
	if len(messages) == 0 {
		return "", messages, nil
	}
	last := messages[len(messages)-1]
	_, blocks := ExtractPromptBlocks(last)
	if last.Role != RoleUser || len(blocks) == 0 {
		return "", messages, nil
	}

	var (
		resumeSessionID string
		resumeCwd       string
		pinnedModel     string
		pinnedThought   string
	)
	if session != nil {
		resumeSessionID = strings.TrimSpace(session.ACPSessionID)
		resumeCwd = strings.TrimSpace(session.ACPCwd)
		pinnedModel = strings.TrimSpace(session.ACPModel)
		pinnedThought = strings.TrimSpace(session.ACPThoughtLevel)
	}
	if resumeCwd == "" {
		resumeCwd = strings.TrimSpace(cfg.Cwd)
		if resumeCwd == "" && session != nil {
			resumeCwd = session.Cwd
		}
	}

	obs := cfg.Observer
	streamed := false
	obs.status("Thinking...")
	defer obs.status("")

	onText := func(delta string) {
		if delta == "" {
			return
		}
		obs.textDelta(delta)
		if strings.TrimSpace(delta) != "" {
			streamed = true
		}
	}
	onThinking := func(delta string) {
		if delta != "" {
			obs.thinkingDelta(delta)
		}
	}
	onTool := func(id, title, status string) {
		if status == "" {
			streamed = false
			if title == "" {
				title = "tool call"
			}
			obs.toolCall(id, title)
			return
		}
		switch status {
		case "completed", "complete", "succeeded", "success":
			obs.toolResult(id, CellResult{OK: true})
		case "failed", "error", "cancelled", "canceled":
			obs.toolResult(id, CellResult{OK: false, Stderr: status})
		}
	}

	res, err := runner.RunPrompt(
		ctx,
		resumeSessionID,
		resumeCwd,
		blocks,
		pinnedModel,
		pinnedThought,
		cfg.Mode,
		onText,
		onThinking,
		onTool,
	)
	if err != nil {
		if ctx.Err() != nil {
			messages = append(messages, TextMessage(RoleAssistant, "[aborted by user]"))
			if session != nil {
				_ = session.SaveMessages(messages, false)
			}
		}
		return "", messages, err
	}

	if res.StopReason == "cancelled" && ctx.Err() != nil {
		messages = append(messages, TextMessage(RoleAssistant, "[aborted by user]"))
		if session != nil {
			_ = session.SaveMessages(messages, false)
		}
		return "", messages, ctx.Err()
	}

	// Persist updated ACP session binding immediately if the runner returned one.
	if session != nil && strings.TrimSpace(res.SessionID) != "" {
		bindCwd := strings.TrimSpace(res.Cwd)
		if bindCwd == "" {
			bindCwd = resumeCwd
		}
		if bindCwd == "" {
			bindCwd = "."
		}
		bindModel := res.Model
		if bindModel == "" {
			bindModel = pinnedModel
		}
		bindThought := res.ThoughtLevel
		if bindThought == "" {
			bindThought = pinnedThought
		}
		bindMode := res.Mode
		if bindMode == "" {
			bindMode = cfg.Mode
		}
		_ = session.SetACPBinding(res.SessionID, bindCwd, bindModel, bindThought, bindMode)
	}

	reply := strings.TrimSpace(res.Text)
	if reply == "" {
		reply = "(ACP agent returned no text)"
	}
	var cleanWarnings []string
	for _, w := range res.Warnings {
		if cw := strings.TrimSpace(w); cw != "" {
			cleanWarnings = append(cleanWarnings, cw)
		}
	}
	if len(cleanWarnings) > 0 {
		note := "[Note: " + strings.Join(cleanWarnings, "; ") + "]"
		reply = reply + "\n\n" + note
		if streamed {
			obs.textDelta("\n\n" + note)
		}
	}

	messages = append(messages, TextMessage(RoleAssistant, reply))
	if session != nil {
		if err := session.SaveMessages(messages, false); err != nil {
			return reply, messages, err
		}
	}
	return reply, messages, nil
}
