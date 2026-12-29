package tui

import (
	"fmt"
	"strings"
	"time"
)

var spinnerFrames = []rune("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")

// SpinnerFrame returns the braille spinner frame for elapsed duration (80ms cadence).
func SpinnerFrame(elapsed time.Duration) string {
	if elapsed < 0 {
		elapsed = 0
	}
	idx := int(elapsed/(80*time.Millisecond)) % len(spinnerFrames)
	return string(spinnerFrames[idx])
}

// FormatDuration formats durations concisely matching render.py: 0.4s, 12s, 1m 30s.
func FormatDuration(d time.Duration) string {
	if d < 0 {
		d = 0
	}
	secs := d.Seconds()
	if secs < 1.0 {
		return fmt.Sprintf("%.1fs", secs)
	}
	whole := int(secs + 0.5)
	if whole < 60 {
		return fmt.Sprintf("%ds", whole)
	}
	mins := whole / 60
	rem := whole % 60
	return fmt.Sprintf("%dm %ds", mins, rem)
}

func formatStopwatch(d time.Duration) string {
	if d < 0 {
		d = 0
	}
	whole := int(d.Seconds())
	if whole < 60 {
		return fmt.Sprintf("%ds", whole)
	}
	return fmt.Sprintf("%dm %ds", whole/60, whole%60)
}

func renderPrefixedLines(text, prefix, contPrefix, prefixStyle, textStyle string, width int) string {
	if width < 20 {
		width = 20
	}
	innerW := max(8, width-CellWidth(prefix))
	rawLines := strings.Split(strings.TrimRight(text, "\n"), "\n")
	if len(rawLines) == 0 {
		rawLines = []string{""}
	}
	var out []string
	for _, raw := range rawLines {
		wrapped := wrapANSI(raw, innerW)
		for _, part := range wrapped {
			p := prefix
			if len(out) > 0 && contPrefix != "" {
				p = contPrefix
			}
			out = append(out, StyleText(prefixStyle, p)+StyleText(textStyle, part))
		}
	}
	return strings.Join(out, "\n")
}

// RenderUserPrompt renders a committed user prompt with "❯ " on the first line only.
func RenderUserPrompt(text string, width int, pal Palette) string {
	return renderPrefixedLines(text, "❯ ", "  ", pal.Accent, pal.Accent, width)
}

// RenderToolCall renders a borderless left-gutter tool call block matching render.py.
func RenderToolCall(name, summary string, pal Palette) string {
	title := name
	if title == "" {
		title = "tool"
	}
	var b strings.Builder
	b.WriteString(StyleText(pal.Muted, "│ "))
	b.WriteString(StyleText(pal.Muted, title))
	if summary != "" {
		for _, line := range strings.Split(strings.TrimRight(summary, "\n"), "\n") {
			b.WriteByte('\n')
			b.WriteString(StyleText(pal.Muted, "│ "))
			b.WriteString(line)
		}
	}
	return b.String()
}

// RenderToolResult renders a borderless left-gutter tool result block.
func RenderToolResult(ok bool, summary string, pal Palette) string {
	title := "out"
	style := pal.Muted
	if !ok {
		title = "error"
		style = pal.Error
	}
	var b strings.Builder
	b.WriteString(StyleText(style, "│ "))
	b.WriteString(StyleText(style, title))
	if summary != "" {
		for _, line := range strings.Split(strings.TrimRight(summary, "\n"), "\n") {
			b.WriteByte('\n')
			b.WriteString(StyleText(style, "│ "))
			b.WriteString(line)
		}
	}
	return b.String()
}

// RenderProgressLine renders the live spinner + label + elapsed stopwatch line.
func RenderProgressLine(spinnerFrame, label string, elapsed time.Duration, pal Palette) string {
	if spinnerFrame == "" {
		spinnerFrame = SpinnerFrame(elapsed)
	}
	if label == "" {
		label = "Thinking..."
	}
	return StyleText(pal.Accent, spinnerFrame+" ") +
		StyleText(pal.Muted, label+" "+formatStopwatch(elapsed))
}

// RenderWelcomeHeader renders the startup Quartz header emitted into scrollback.
func RenderWelcomeHeader(version, model, cwd, sessionID string, pal Palette) string {
	var b strings.Builder
	title := "Quartz"
	if version != "" {
		title += " v" + strings.TrimPrefix(version, "v")
	}
	b.WriteString(StyleText(pal.Brand, title))
	if model != "" {
		b.WriteString(StyleText(pal.Muted, bannerSep))
		b.WriteString(StyleText(pal.Accent, model))
	}
	if cwd != "" {
		b.WriteByte('\n')
		b.WriteString(StyleText(pal.Muted, shortPath(cwd)))
		if sessionID != "" {
			b.WriteString(StyleText(pal.Muted, bannerSep+"session "+sessionID))
		}
	} else if sessionID != "" {
		b.WriteByte('\n')
		b.WriteString(StyleText(pal.Muted, "session "+sessionID))
	}
	return b.String()
}
