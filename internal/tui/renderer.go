package tui

import (
	"fmt"
	"io"
	"strings"
	"sync"

	"github.com/danielwijaya93/quartz/internal/core"
)

// TurnRenderer renders streaming core.TurnObserver events into scrollback.
// It is safe for concurrent use by observer callbacks.
type TurnRenderer struct {
	mu          sync.Mutex
	out         io.Writer
	color       bool
	tty         bool
	md          *MarkdownRenderer
	spinnerIdx  int
	statusShown bool
	streamedAny bool
	needNewline bool
}

// NewTurnRenderer constructs a TurnRenderer targeting out.
func NewTurnRenderer(out io.Writer, color, tty bool) *TurnRenderer {
	return &TurnRenderer{
		out:   out,
		color: color,
		tty:   tty,
		md:    NewMarkdownRenderer(color),
	}
}

// Observer returns a *core.TurnObserver wired to this renderer.
func (r *TurnRenderer) Observer() *core.TurnObserver {
	return &core.TurnObserver{
		OnStatus:        r.onStatus,
		OnThinkingDelta: r.onThinking,
		OnTextDelta:     r.onText,
		OnToolCall:      r.onToolCall,
		OnToolResult:    r.onToolResult,
		OnCompaction:    r.onCompaction,
	}
}

func (r *TurnRenderer) clearStatusLocked() {
	if !r.statusShown {
		return
	}
	if r.tty {
		_, _ = io.WriteString(r.out, "\r"+ansiClearLine)
	} else {
		_, _ = io.WriteString(r.out, "\n")
	}
	r.statusShown = false
}

func (r *TurnRenderer) showStatusLocked(label string) {
	frame := spinnerFrames[r.spinnerIdx%len(spinnerFrames)]
	r.spinnerIdx++
	if r.tty {
		if r.color {
			_, _ = fmt.Fprintf(r.out, "\r%s%s%s%s %s…%s", ansiClearLine, ansiDim, ansiItalic, frame, label, ansiReset)
		} else {
			_, _ = fmt.Fprintf(r.out, "\r%s %s…", frame, label)
		}
		r.statusShown = true
		return
	}
	if !r.statusShown {
		if r.color {
			_, _ = fmt.Fprintf(r.out, "%s%s%s %s…%s\n", ansiDim, ansiItalic, frame, label, ansiReset)
		} else {
			_, _ = fmt.Fprintf(r.out, "%s %s…\n", frame, label)
		}
		r.statusShown = true
	}
}

func (r *TurnRenderer) onStatus(label string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if strings.TrimSpace(label) == "" {
		r.clearStatusLocked()
		return
	}
	r.showStatusLocked(label)
}

func (r *TurnRenderer) onThinking(text string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.streamedAny {
		return
	}
	_ = text
	r.showStatusLocked("thinking")
}

func (r *TurnRenderer) onText(text string) {
	if text == "" {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	r.clearStatusLocked()
	rendered := r.md.Write(text)
	if rendered != "" {
		_, _ = io.WriteString(r.out, rendered)
		r.needNewline = !strings.HasSuffix(rendered, "\n")
	} else {
		r.needNewline = true
	}
	r.streamedAny = true
}

func (r *TurnRenderer) onToolCall(toolCallID, input string) {
	_ = toolCallID
	r.mu.Lock()
	defer r.mu.Unlock()
	r.clearStatusLocked()
	if tail := r.md.Flush(); tail != "" {
		_, _ = io.WriteString(r.out, tail+"\n")
		r.needNewline = false
	} else if r.needNewline {
		_, _ = io.WriteString(r.out, "\n")
		r.needNewline = false
	}

	name, preview := formatToolLabel(input)
	if r.color {
		if preview != "" {
			_, _ = fmt.Fprintf(r.out, "%s▸ %s%s %s%s%s\n", ansiYellow, name, ansiReset, ansiDim, preview, ansiReset)
		} else {
			_, _ = fmt.Fprintf(r.out, "%s▸ %s%s\n", ansiYellow, name, ansiReset)
		}
	} else {
		if preview != "" {
			_, _ = fmt.Fprintf(r.out, "▸ %s %s\n", name, preview)
		} else {
			_, _ = fmt.Fprintf(r.out, "▸ %s\n", name)
		}
	}
}

func (r *TurnRenderer) onToolResult(toolCallID string, res core.CellResult) {
	_ = toolCallID
	r.mu.Lock()
	defer r.mu.Unlock()
	r.clearStatusLocked()

	summary := summarizeCellResult(res)
	mark := "✓"
	markColor := ansiGreen
	if !res.OK {
		mark = "✗"
		markColor = ansiRed
	}
	if r.color {
		_, _ = fmt.Fprintf(r.out, "  %s%s%s %s%s%s\n", markColor, mark, ansiReset, ansiDim, summary, ansiReset)
	} else {
		_, _ = fmt.Fprintf(r.out, "  %s %s\n", mark, summary)
	}
}

func (r *TurnRenderer) onCompaction(res core.CompactionResult) {
	if !res.Changed() {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	r.clearStatusLocked()
	msg := fmt.Sprintf("↻ compacted (%d → %d tokens)", res.EstimatedTokensBefore, res.EstimatedTokensAfter)
	if r.color {
		_, _ = fmt.Fprintf(r.out, "%s%s%s\n", ansiDim, msg, ansiReset)
	} else {
		_, _ = fmt.Fprintf(r.out, "%s\n", msg)
	}
}

// Finish clears any active spinner, flushes buffered markdown, prints finalText
// if no streaming deltas were received, and ends the turn on a clean newline.
func (r *TurnRenderer) Finish(finalText string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.clearStatusLocked()
	if tail := r.md.Flush(); tail != "" {
		_, _ = io.WriteString(r.out, tail)
		r.needNewline = true
	}
	if !r.streamedAny && finalText != "" {
		rendered := FormatMarkdown(finalText, r.color)
		_, _ = io.WriteString(r.out, rendered)
		r.needNewline = !strings.HasSuffix(rendered, "\n")
	}
	if r.needNewline {
		_, _ = io.WriteString(r.out, "\n")
		r.needNewline = false
	}
}

func formatToolLabel(input string) (name, preview string) {
	trimmed := strings.TrimSpace(input)
	if trimmed == "" {
		return "tool", ""
	}
	firstLine, _, _ := strings.Cut(trimmed, "\n")
	firstLine = strings.TrimSpace(firstLine)
	if idx := strings.Index(firstLine, ":"); idx > 0 && idx <= 16 {
		cand := strings.TrimSpace(firstLine[:idx])
		if !strings.Contains(cand, " ") {
			return cand, truncate(strings.TrimSpace(firstLine[idx+1:]), 60)
		}
	}
	if idx := strings.Index(firstLine, " "); idx > 0 && idx <= 16 {
		return firstLine[:idx], truncate(strings.TrimSpace(firstLine[idx+1:]), 60)
	}
	return truncate(firstLine, 24), ""
}

func summarizeCellResult(res core.CellResult) string {
	for _, s := range []string{res.Stdout, res.Result, res.Stderr} {
		line := firstNonEmptyLine(s)
		if line != "" {
			return truncate(line, 72)
		}
	}
	if res.OK {
		return "ok"
	}
	return "failed"
}

func firstNonEmptyLine(s string) string {
	for _, line := range strings.Split(s, "\n") {
		t := strings.TrimSpace(line)
		if t != "" {
			return t
		}
	}
	return ""
}

func truncate(s string, max int) string {
	rs := []rune(s)
	if len(rs) <= max {
		return s
	}
	if max <= 1 {
		return string(rs[:max])
	}
	return string(rs[:max-1]) + "…"
}
