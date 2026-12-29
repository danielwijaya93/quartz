// Package tui implements Quartz's native ANSI scrollback interactive TUI.
//
// It deliberately avoids alternate-screen hijacking so completed output stays
// in the terminal's native scrollback (see docs/adr/0002-native-ansi-tui.md).
package tui

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/signal"
	"strings"
	"syscall"

	"github.com/danielwijaya93/quartz/internal/core"
)

// DefaultSlashCommands lists the standard slash commands offered for Tab completion.
var DefaultSlashCommands = []string{
	"/help",
	"/model",
	"/effort",
	"/compact",
	"/clear",
	"/sessions",
	"/status",
	"/exit",
}

// AppConfig wires the interactive TUI to its host agent loop and command handler
// via decoupled callbacks so internal/tui never depends on internal/cli.
type AppConfig struct {
	PromptLabel   string
	ModelLabel    func() string
	SessionID     func() string
	RunTurn       func(ctx context.Context, input string, obs *core.TurnObserver) (string, error)
	HandleSlash   func(line string) (handled bool, output string, shouldExit bool)
	SlashCommands []string
	In            io.Reader
	Out           io.Writer
	Err           io.Writer
}

func (c AppConfig) normalized() AppConfig {
	if c.PromptLabel == "" {
		c.PromptLabel = "quartz"
	}
	if len(c.SlashCommands) == 0 {
		c.SlashCommands = DefaultSlashCommands
	}
	if c.In == nil {
		c.In = os.Stdin
	}
	if c.Out == nil {
		c.Out = os.Stdout
	}
	if c.Err == nil {
		c.Err = os.Stderr
	}
	return c
}

// Run starts the interactive TUI loop and blocks until the user exits, EOF is
// reached, or ctx is cancelled.
func Run(ctx context.Context, cfg AppConfig) error {
	cfg = cfg.normalized()

	fd, ttyIn := isTTY(cfg.In)
	ttyOut := outIsTTY(cfg.Out)
	color := ttyOut && os.Getenv("NO_COLOR") == ""

	printHeader(cfg, color)

	if !ttyIn {
		return runNonTTY(ctx, cfg, color)
	}
	return runTTY(ctx, cfg, fd, ttyOut, color)
}

func printHeader(cfg AppConfig, color bool) {
	model := ""
	if cfg.ModelLabel != nil {
		model = cfg.ModelLabel()
	}
	sessionID := ""
	if cfg.SessionID != nil {
		sessionID = cfg.SessionID()
	}
	if model == "" {
		model = "default"
	}
	if sessionID == "" {
		sessionID = "new"
	}

	if color {
		_, _ = fmt.Fprintf(cfg.Out, "%s%squartz v2 (Go)%s\n", ansiBold, ansiCyan, ansiReset)
		_, _ = fmt.Fprintf(cfg.Out, "%smodel: %s  session: %s%s\n", ansiDim, model, sessionID, ansiReset)
		_, _ = fmt.Fprintf(cfg.Out, "%stype /help for commands, Ctrl+C to cancel turn, Ctrl+D to exit%s\n\n", ansiDim, ansiReset)
	} else {
		_, _ = fmt.Fprintf(cfg.Out, "quartz v2 (Go)\n")
		_, _ = fmt.Fprintf(cfg.Out, "model: %s  session: %s\n", model, sessionID)
		_, _ = fmt.Fprintf(cfg.Out, "type /help for commands, Ctrl+C to cancel turn, Ctrl+D to exit\n\n")
	}
}

func runNonTTY(ctx context.Context, cfg AppConfig, color bool) error {
	scanner := bufio.NewScanner(cfg.In)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)

	var pending strings.Builder
	for {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if pending.Len() == 0 {
			_, _ = fmt.Fprintf(cfg.Out, "%s> ", cfg.PromptLabel)
		} else {
			_, _ = io.WriteString(cfg.Out, "... ")
		}
		if !scanner.Scan() {
			if err := scanner.Err(); err != nil {
				return err
			}
			_, _ = io.WriteString(cfg.Out, "\n")
			return nil
		}
		line := scanner.Text()
		if strings.HasSuffix(line, "\\") {
			pending.WriteString(strings.TrimSuffix(line, "\\"))
			pending.WriteByte('\n')
			continue
		}
		if pending.Len() > 0 {
			pending.WriteString(line)
			line = pending.String()
			pending.Reset()
		}
		if shouldExit := dispatchInput(ctx, cfg, line, color, false); shouldExit {
			return nil
		}
	}
}

type inputMsg struct {
	ev  KeyEvent
	err error
}

func runTTY(ctx context.Context, cfg AppConfig, fd int, ttyOut, color bool) error {
	restore, err := enableRawMode(fd)
	if err != nil {
		return runNonTTY(ctx, cfg, color)
	}
	defer restore()

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGTERM, syscall.SIGHUP)
	defer signal.Stop(sigCh)

	keyCh := make(chan inputMsg, 16)
	readerDone := make(chan struct{})
	go func() {
		defer close(readerDone)
		br := bufio.NewReader(cfg.In)
		for {
			ev, err := readKey(br)
			keyCh <- inputMsg{ev: ev, err: err}
			if err != nil {
				return
			}
		}
	}()

	editor := NewEditor(cfg.SlashCommands)
	prompt := fmt.Sprintf("%s> ", cfg.PromptLabel)
	contPrompt := strings.Repeat(" ", len(cfg.PromptLabel)-1) + ".. "
	if len(cfg.PromptLabel) == 0 {
		contPrompt = ".. "
	}

	renderDock := func() {
		text := editor.Text()
		cursor := editor.Cursor()
		var b strings.Builder
		if ttyOut {
			b.WriteString(ansiSyncStart)
		}
		b.WriteByte('\r')
		b.WriteString(ansiClearLine)
		if !strings.Contains(text, "\n") {
			if color {
				b.WriteString(ansiBold + ansiCyan + prompt + ansiReset)
			} else {
				b.WriteString(prompt)
			}
			b.WriteString(text)
			// Move cursor left from end to cursor position.
			back := len([]rune(text)) - cursor
			if back > 0 {
				fmt.Fprintf(&b, "\x1b[%dD", back)
			}
		} else {
			lines := strings.Split(text, "\n")
			for i, ln := range lines {
				if i > 0 {
					b.WriteString("\n\r" + ansiClearLine)
				}
				p := prompt
				if i > 0 {
					p = contPrompt
				}
				if color {
					b.WriteString(ansiBold + ansiCyan + p + ansiReset)
				} else {
					b.WriteString(p)
				}
				b.WriteString(ln)
			}
		}
		if ttyOut {
			b.WriteString(ansiSyncEnd)
		}
		_, _ = io.WriteString(cfg.Out, b.String())
	}

	renderDock()

	for {
		select {
		case <-ctx.Done():
			_, _ = io.WriteString(cfg.Out, "\n")
			return ctx.Err()
		case <-sigCh:
			restore()
			_, _ = io.WriteString(cfg.Out, "\n")
			return nil
		case msg := <-keyCh:
			if msg.err != nil {
				_, _ = io.WriteString(cfg.Out, "\n")
				if errors.Is(msg.err, io.EOF) {
					return nil
				}
				return msg.err
			}
			res := editor.HandleKey(msg.ev)
			if len(res.Candidates) > 1 {
				_, _ = fmt.Fprintf(cfg.Out, "\n%s%s%s\n", ansiDim, strings.Join(res.Candidates, "  "), ansiReset)
			}
			switch res.Action {
			case ActionExit:
				_, _ = io.WriteString(cfg.Out, "\n")
				return nil
			case ActionCancel:
				renderDock()
			case ActionSubmit:
				_, _ = io.WriteString(cfg.Out, "\n")
				shouldExit := runTTYSubmission(ctx, cfg, res.Text, keyCh, sigCh, restore, color, ttyOut)
				if shouldExit {
					return nil
				}
				renderDock()
			default:
				renderDock()
			}
		}
	}
}

func runTTYSubmission(
	ctx context.Context,
	cfg AppConfig,
	input string,
	keyCh <-chan inputMsg,
	sigCh <-chan os.Signal,
	restore func(),
	color, ttyOut bool,
) bool {
	trimmed := strings.TrimSpace(input)
	if trimmed == "" {
		return false
	}
	if strings.HasPrefix(trimmed, "/") && cfg.HandleSlash != nil {
		handled, output, shouldExit := cfg.HandleSlash(trimmed)
		if output != "" {
			if !strings.HasSuffix(output, "\n") {
				output += "\n"
			}
			_, _ = io.WriteString(cfg.Out, output)
		}
		if handled || shouldExit {
			return shouldExit
		}
	}
	if cfg.RunTurn == nil {
		return false
	}

	turnCtx, cancelTurn := context.WithCancel(ctx)
	defer cancelTurn()

	renderer := NewTurnRenderer(cfg.Out, color, ttyOut)
	type turnOutcome struct {
		text string
		err  error
	}
	done := make(chan turnOutcome, 1)
	go func() {
		text, err := cfg.RunTurn(turnCtx, input, renderer.Observer())
		done <- turnOutcome{text: text, err: err}
	}()

	for {
		select {
		case <-ctx.Done():
			cancelTurn()
			res := <-done
			renderer.Finish(res.text)
			return true
		case <-sigCh:
			cancelTurn()
			restore()
			<-done
			return true
		case msg := <-keyCh:
			if msg.err != nil {
				cancelTurn()
				<-done
				return true
			}
			if msg.ev.Kind == KeyCtrlC {
				cancelTurn()
			}
		case res := <-done:
			renderer.Finish(res.text)
			if res.err != nil {
				if errors.Is(res.err, context.Canceled) {
					if color {
						_, _ = fmt.Fprintf(cfg.Err, "%s[turn cancelled]%s\n", ansiDim, ansiReset)
					} else {
						_, _ = fmt.Fprintln(cfg.Err, "[turn cancelled]")
					}
				} else {
					if color {
						_, _ = fmt.Fprintf(cfg.Err, "%serror: %v%s\n", ansiRed, res.err, ansiReset)
					} else {
						_, _ = fmt.Fprintf(cfg.Err, "error: %v\n", res.err)
					}
				}
			}
			return false
		}
	}
}

func dispatchInput(ctx context.Context, cfg AppConfig, input string, color, ttyOut bool) bool {
	trimmed := strings.TrimSpace(input)
	if trimmed == "" {
		return false
	}
	if strings.HasPrefix(trimmed, "/") && cfg.HandleSlash != nil {
		handled, output, shouldExit := cfg.HandleSlash(trimmed)
		if output != "" {
			if !strings.HasSuffix(output, "\n") {
				output += "\n"
			}
			_, _ = io.WriteString(cfg.Out, output)
		}
		if handled || shouldExit {
			return shouldExit
		}
	}
	if cfg.RunTurn == nil {
		return false
	}
	renderer := NewTurnRenderer(cfg.Out, color, ttyOut)
	text, err := cfg.RunTurn(ctx, input, renderer.Observer())
	renderer.Finish(text)
	if err != nil {
		if errors.Is(err, context.Canceled) {
			_, _ = fmt.Fprintln(cfg.Err, "[turn cancelled]")
		} else {
			_, _ = fmt.Fprintf(cfg.Err, "error: %v\n", err)
		}
	}
	return false
}
