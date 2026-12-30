package tui

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/signal"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/danielwijaya93/quartz/internal/background"
	"github.com/danielwijaya93/quartz/internal/core"
)

const (
	doubleCtrlCWindow = 1500 * time.Millisecond
	escFlushDelay     = 30 * time.Millisecond
	spinnerTickRate   = 100 * time.Millisecond
	shellCmdTimeout   = 60 * time.Second
	shellCmdMaxBytes  = 64 * 1024
)

// AppConfig configures the NativeDock interactive TUI event loop.
type AppConfig struct {
	Version         string
	Cwd             string
	HomeDir         string
	Theme           string
	ModelLabel      func() string
	EffortLabel     func() string
	SessionID       func() string
	UsageInfo       func() (promptTokens, maxContextTokens int)
	InitialMessages     []core.Message
	Models              func() []string
	Providers           func() []ProviderOption
	DiscoverModels      func(ctx context.Context, providerID string) (models []string, efforts []string, err error)
	OnModelEffortSelect func(providerID, modelID, effort string, saveAsDefault bool) error
	Sessions            func() []PickerOption
	OnSelectSession     func(id string) error
	OnThemeChange       func(theme string)
	LoadSettings        func() SettingsValues
	SaveSettings        func(SettingsValues) error
	ConfiguredProviders func() map[string]bool
	SaveAuth            func(provider, apiKey, baseURL string) error
	DeleteAuth          func(provider string) (bool, error)
	MCPServers          func() []MCPServerStatus
	RunTurn             func(ctx context.Context, input string, obs *core.TurnObserver) (string, error)
	HandleSlash         func(line string) (handled bool, output string, shouldExit bool)
	BgManager           *background.Manager
	HistoryPath         string
	In                  io.Reader
	Out                 io.Writer
	Err                 io.Writer
}

type modalKind int

const (
	modalNone modalKind = iota
	modalPalette
	modalTheme
	modalModel
	modalEffort
	modalSessions
	modalLogout
)

// NativeDock implements Quartz's scrollback-native inline bottom dock TUI.
type NativeDock struct {
	cfg      AppConfig
	pal      Palette
	theme    string
	prevPal  Palette
	renderer *InlineRenderer
	decoder  *KeyDecoder
	editor   *TextBuffer
	history  *HistoryNavigator
	engine   *CompletionEngine
	popup    *CompletionPopup

	modal     *PickerModal
	modalKind modalKind
	screen    InlineScreen

	modelPickFromSettings bool
	pendingProviderID     string
	pendingProviderLabel  string

	turnRunning   bool
	aborting      bool
	turnStart     time.Time
	turnCancel    context.CancelFunc
	progressLabel string
	statusLine    string
	lastIdleCtrlC time.Time
	exiting       bool

	commandOutputLines  []string
	commandOutputScroll int
	lastCmdWindow       *CommandOutputWindow
	lastTurnSummary     string

	sizeFn func() (int, int)

	mu     sync.Mutex
	uiCh   chan func()
	doneCh chan struct{}
}

// Run starts the Quartz NativeDock TUI with the provided configuration.
// When In or Out is not a TTY, it automatically falls back to line-buffered mode.
func Run(ctx context.Context, cfg AppConfig) error {
	dock := NewNativeDock(cfg)
	return dock.Run(ctx)
}

// NewNativeDock constructs a NativeDock initialized from cfg.
func NewNativeDock(cfg AppConfig) *NativeDock {
	if cfg.In == nil {
		cfg.In = os.Stdin
	}
	if cfg.Out == nil {
		cfg.Out = os.Stdout
	}
	if cfg.Err == nil {
		cfg.Err = os.Stderr
	}
	if cfg.Cwd == "" {
		if wd, err := os.Getwd(); err == nil {
			cfg.Cwd = wd
		}
	}
	if cfg.HomeDir == "" {
		if home, err := os.UserHomeDir(); err == nil {
			cfg.HomeDir = home
		}
	}
	if cfg.HistoryPath == "" {
		cfg.HistoryPath = DefaultHistoryPath()
	}

	pal := PaletteForName(cfg.Theme)
	d := &NativeDock{
		cfg:      cfg,
		pal:      pal,
		theme:    pal.Name,
		renderer: NewInlineRenderer(cfg.Out),
		decoder:  NewKeyDecoder(),
		editor:   NewTextBuffer(),
		history:  NewHistoryNavigator(cfg.HistoryPath),
		engine:   NewCompletionEngineWithHome(cfg.HomeDir, cfg.Cwd, nil),
		popup:    NewCompletionPopup(),
		uiCh:     make(chan func(), 128),
		doneCh:   make(chan struct{}),
	}
	d.sizeFn = func() (int, int) {
		if f, ok := d.cfg.Out.(*os.File); ok {
			return TerminalSize(int(f.Fd()))
		}
		if f, ok := d.cfg.In.(*os.File); ok {
			return TerminalSize(int(f.Fd()))
		}
		return 80, 24
	}
	return d
}

// Theme returns the currently active theme name.
func (d *NativeDock) Theme() string {
	return d.theme
}

// SetTheme switches the active palette by name and notifies OnThemeChange.
func (d *NativeDock) SetTheme(name string) {
	pal := PaletteForName(name)
	d.pal = pal
	d.theme = pal.Name
	if d.cfg.OnThemeChange != nil {
		d.cfg.OnThemeChange(pal.Name)
	}
}

func (d *NativeDock) modelLabel() string {
	if d.cfg.ModelLabel != nil {
		return d.cfg.ModelLabel()
	}
	return ""
}

func (d *NativeDock) effortLabel() string {
	if d.cfg.EffortLabel != nil {
		return d.cfg.EffortLabel()
	}
	return ""
}

func (d *NativeDock) sessionID() string {
	if d.cfg.SessionID != nil {
		return d.cfg.SessionID()
	}
	return ""
}

func (d *NativeDock) usageInfo() (int, int) {
	if d.cfg.UsageInfo != nil {
		return d.cfg.UsageInfo()
	}
	return 0, 0
}

func (d *NativeDock) bgCount() int {
	if d.cfg.BgManager != nil {
		return d.cfg.BgManager.RunningCount()
	}
	return 0
}

func (d *NativeDock) termWidth() int {
	cols, _ := d.sizeFn()
	if cols < 20 {
		return 20
	}
	return cols
}

func (d *NativeDock) isTTY() bool {
	inFile, inOK := d.cfg.In.(*os.File)
	outFile, outOK := d.cfg.Out.(*os.File)
	if !inOK || !outOK {
		return false
	}
	return IsTTY(int(inFile.Fd())) && IsTTY(int(outFile.Fd()))
}

// Run executes either the raw-TTY inline dock event loop or the non-TTY fallback.
func (d *NativeDock) Run(ctx context.Context) error {
	if !d.isTTY() {
		return d.runNonTTY(ctx)
	}
	return d.runTTY(ctx)
}

func (d *NativeDock) postUI(fn func()) {
	select {
	case d.uiCh <- fn:
	default:
	}
}

func (d *NativeDock) postUIBlocking(fn func()) {
	select {
	case d.uiCh <- fn:
	case <-d.doneCh:
	}
}

func (d *NativeDock) renderReplayText(width int) string {
	if len(d.cfg.InitialMessages) == 0 {
		return ""
	}
	var b strings.Builder
	b.WriteString(RenderWelcomeHeader(d.cfg.Version, d.modelLabel(), d.cfg.Cwd, d.sessionID(), d.pal))
	b.WriteByte('\n')

	toolOutputs := make(map[string]string)
	for _, m := range d.cfg.InitialMessages {
		if m.Role == core.RoleTool && m.ToolCallID != "" {
			toolOutputs[m.ToolCallID] = messageText(m)
		}
	}

	for _, m := range d.cfg.InitialMessages {
		switch m.Role {
		case core.RoleUser:
			text := messageText(m)
			if isHarnessNotice(text) {
				continue
			}
			b.WriteString(RenderUserPrompt(text, width, d.pal))
			b.WriteByte('\n')
		case core.RoleAssistant:
			if text := messageText(m); strings.TrimSpace(text) != "" {
				b.WriteString(FormatMarkdown(text, width, d.pal))
				b.WriteByte('\n')
			}
			for _, tc := range m.ToolCalls {
				summary := truncateRunes(tc.Function.Arguments, 120)
				b.WriteString(RenderToolCall(tc.Function.Name, summary, d.pal))
				b.WriteByte('\n')
				if out, ok := toolOutputs[tc.ID]; ok && out != "" {
					isErr := strings.Contains(out, "[stderr]") || strings.HasPrefix(out, "[error]")
					b.WriteString(RenderToolResult(!isErr, firstLine(out, 100), d.pal))
					b.WriteByte('\n')
				}
			}
		}
	}
	return b.String()
}

func (d *NativeDock) runNonTTY(ctx context.Context) error {
	width := d.termWidth()
	if len(d.cfg.InitialMessages) > 0 {
		_, _ = io.WriteString(d.cfg.Out, d.renderReplayText(width))
	}

	sc := bufio.NewScanner(d.cfg.In)
	sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)

	for sc.Scan() {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		line := strings.TrimSpace(sc.Text())
		if line == "" {
			continue
		}

		if cmd, ok := parseShellCommand(line); ok {
			out := d.runShellSync(ctx, cmd, width)
			_, _ = io.WriteString(d.cfg.Out, out+"\n")
			continue
		}

		if strings.HasPrefix(line, "/") {
			handled, output, shouldExit := d.handleSlashNonInteractive(line)
			if output != "" {
				_, _ = io.WriteString(d.cfg.Out, output+"\n")
			}
			if shouldExit {
				return nil
			}
			if handled {
				continue
			}
			if expanded, matched := core.ExpandSkillPrompt(line, d.cfg.HomeDir, d.cfg.Cwd); matched != "" {
				line = expanded
			}
		}

		if d.cfg.RunTurn == nil {
			continue
		}

		_, _ = io.WriteString(d.cfg.Out, RenderUserPrompt(line, width, d.pal)+"\n")
		var streamed bool
		obs := &core.TurnObserver{
			OnTextDelta: func(text string) {
				streamed = true
				_, _ = io.WriteString(d.cfg.Out, text)
			},
			OnToolCall: func(toolCallID, input string) {
				_, _ = io.WriteString(d.cfg.Out, RenderToolCall(toolCallID, firstLine(input, 100), d.pal)+"\n")
			},
			OnToolResult: func(toolCallID string, res core.CellResult) {
				summary := res.Stdout
				if !res.OK && res.Stderr != "" {
					summary = res.Stderr
				}
				_, _ = io.WriteString(d.cfg.Out, RenderToolResult(res.OK, firstLine(summary, 100), d.pal)+"\n")
			},
		}

		resp, err := d.cfg.RunTurn(ctx, line, obs)
		if streamed {
			_, _ = io.WriteString(d.cfg.Out, "\n")
		}
		if err != nil {
			_, _ = io.WriteString(d.cfg.Err, StyleText(d.pal.Error, "Error: "+err.Error())+"\n")
			continue
		}
		if !streamed && strings.TrimSpace(resp) != "" {
			_, _ = io.WriteString(d.cfg.Out, FormatMarkdown(resp, width, d.pal)+"\n")
		}
	}
	return sc.Err()
}

func (d *NativeDock) runTTY(ctx context.Context) error {
	inFile := d.cfg.In.(*os.File)
	term := NewTerminalSession(int(inFile.Fd()), d.cfg.Out)
	if err := term.Enter(); err != nil {
		return err
	}
	defer func() {
		close(d.doneCh)
		d.renderer.Clear()
		_ = term.Close()
	}()

	var prevOnComplete func(*background.Job)
	if d.cfg.BgManager != nil {
		prevOnComplete = d.cfg.BgManager.OnComplete
		d.cfg.BgManager.OnComplete = func(j *background.Job) {
			if prevOnComplete != nil {
				prevOnComplete(j)
			}
			d.postUI(func() {
				msg := fmt.Sprintf("[bg #%s %s exit:%d] %s", j.ID, j.Status, j.ExitCode, firstLine(j.Command, 60))
				d.renderer.EmitScrollback(StyleText(d.pal.Muted, msg) + "\n")
				d.paintNow()
			})
		}
		defer func() {
			d.cfg.BgManager.OnComplete = prevOnComplete
		}()
	}

	_ = d.history.Load()
	width := d.termWidth()
	if len(d.cfg.InitialMessages) > 0 {
		d.renderer.EmitScrollback(d.renderReplayText(width))
	}
	d.paintNow()

	inputCh := make(chan []byte, 32)
	eofCh := make(chan struct{})
	go func() {
		buf := make([]byte, 4096)
		for {
			n, err := inFile.Read(buf)
			if n > 0 {
				cp := make([]byte, n)
				copy(cp, buf[:n])
				inputCh <- cp
			}
			if err != nil {
				close(eofCh)
				return
			}
		}
	}()

	winchCh := make(chan os.Signal, 1)
	signal.Notify(winchCh, syscall.SIGWINCH)
	defer signal.Stop(winchCh)

	ticker := time.NewTicker(spinnerTickRate)
	defer ticker.Stop()

	var escTimer *time.Timer
	var escCh <-chan time.Time
	stopEscTimer := func() {
		if escTimer != nil {
			escTimer.Stop()
			escTimer = nil
			escCh = nil
		}
	}
	defer stopEscTimer()

	for !d.exiting {
		select {
		case <-ctx.Done():
			d.abortTurn()
			return ctx.Err()
		case <-eofCh:
			d.abortTurn()
			return nil
		case data := <-inputCh:
			stopEscTimer()
			for _, ev := range d.decoder.Feed(data) {
				d.handleEvent(ctx, ev)
				if d.exiting {
					break
				}
			}
			if d.decoder.HasPendingEscape() {
				escTimer = time.NewTimer(escFlushDelay)
				escCh = escTimer.C
			}
			if !d.exiting {
				d.paintNow()
			}
		case <-escCh:
			stopEscTimer()
			for _, ev := range d.decoder.FlushEscape() {
				d.handleEvent(ctx, ev)
				if d.exiting {
					break
				}
			}
			if !d.exiting {
				d.paintNow()
			}
		case <-ticker.C:
			if d.turnRunning {
				d.paintNow()
			}
		case <-winchCh:
			d.paintNow()
		case fn := <-d.uiCh:
			fn()
		}
	}

	d.abortTurn()
	return nil
}

// ComposeFrame builds the current immutable DockFrame for the given terminal width.
func (d *NativeDock) ComposeFrame(width int) DockFrame {
	if width < 20 {
		width = 20
	}
	editorWidth := width - 2
	if editorWidth < 1 {
		editorWidth = 1
	}

	inputLines, cursorRow, cursorCol := d.editor.VisualLines(editorWidth)
	promptTokens, maxContextTokens := d.usageInfo()
	banner := BannerState{
		Model:            d.modelLabel(),
		Effort:           d.effortLabel(),
		Cwd:              d.cfg.Cwd,
		PromptTokens:     promptTokens,
		MaxContextTokens: maxContextTokens,
		BgCount:          d.bgCount(),
	}

	state := DockFrameState{
		StatusLine:          d.statusLine,
		InputLines:          inputLines,
		CursorRow:           cursorRow,
		CursorCol:           cursorCol,
		Banner:              banner,
		TurnRunning:         d.turnRunning,
		Aborting:            d.aborting,
		CommandOutputLines:  d.commandOutputLines,
		CommandOutputScroll: d.commandOutputScroll,
		MaxHeight:           d.termHeight(),
	}

	if d.turnRunning {
		elapsed := time.Since(d.turnStart)
		label := d.progressLabel
		if label == "" {
			label = "thinking"
		}
		state.ProgressLine = RenderProgressLine(SpinnerFrame(elapsed), label, elapsed, d.pal)
	}

	if d.popup.Visible() {
		items := make([]CompletionItem, len(d.popup.Items))
		for i, c := range d.popup.Items {
			items[i] = CompletionItem{
				Value:   c.Value,
				Display: c.Display,
				Meta:    c.Meta,
			}
		}
		state.Completions = items
		state.SelectedIdx = d.popup.Index
	}

	if d.screen != nil {
		sLines, sRow, sCol := d.screen.RenderWithCursor(width)
		state.ModalLines = sLines
		state.CursorInModal = true
		state.CursorRow = sRow
		state.CursorCol = sCol
	} else if d.modal != nil {
		mLines, mRow, mCol := d.modal.RenderWithCursor(width)
		state.ModalLines = mLines
		state.CursorInModal = true
		state.CursorRow = mRow
		state.CursorCol = mCol
	}

	frame := ComposeDockFrame(state, width, d.pal)
	d.lastCmdWindow = frame.CommandOutputWindow
	if frame.CommandOutputWindow != nil {
		d.commandOutputScroll = frame.CommandOutputWindow.ScrollOffset
	}
	return frame
}

func (d *NativeDock) termHeight() int {
	if d.sizeFn != nil {
		_, h := d.sizeFn()
		if h > 0 {
			return h
		}
	}
	return 24
}

func (d *NativeDock) setCommandOutput(text string) {
	trimmed := strings.TrimRight(text, "\n")
	if strings.TrimSpace(trimmed) == "" {
		d.clearCommandOutput()
		return
	}
	d.commandOutputLines = strings.Split(strings.ReplaceAll(trimmed, "\r\n", "\n"), "\n")
	d.commandOutputScroll = 0
}

func (d *NativeDock) clearCommandOutput() {
	d.commandOutputLines = nil
	d.commandOutputScroll = 0
	d.lastCmdWindow = nil
}

func (d *NativeDock) paintNow() {
	d.renderer.PaintDock(d.ComposeFrame(d.termWidth()))
}

func (d *NativeDock) handleEvent(ctx context.Context, ev InputEvent) {
	if d.screen != nil {
		d.screen.HandleEvent(ev)
		if d.screen.Done() {
			finished := d.screen
			d.screen = nil
			switch s := finished.(type) {
			case *SettingsScreen:
				if s.OpenModelPicker() {
					d.openModelPicker(true)
				}
			case *ProviderPickerScreen:
				if s.Cancelled() || s.Selected() == nil {
					if d.modelPickFromSettings {
						d.modelPickFromSettings = false
						d.openSettingsScreen()
					}
					return
				}
				sel := s.Selected()
				provID := sel.ID
				provLabel := sel.Label
				d.pendingProviderID = provID
				d.pendingProviderLabel = provLabel
				if d.cfg.DiscoverModels == nil {
					mp := NewModelEffortPickerScreen("Model ("+provLabel+")", nil, nil, d.modelLabel(), d.effortLabel(), true)
					mp.SetPalette(d.pal)
					d.screen = mp
					return
				}
				d.statusLine = StyleText(d.pal.Muted, "Discovering models from "+provLabel+"...")
				if d.isTTY() {
					d.paintNow()
				}
				go func() {
					models, efforts, discErr := d.cfg.DiscoverModels(ctx, provID)
					d.postUIBlocking(func() {
						// Only apply if user has not switched to another screen/provider meanwhile.
						if d.pendingProviderID != provID || d.screen != nil {
							return
						}
						d.statusLine = ""
						if discErr != nil {
							d.renderer.EmitScrollback(StyleText(d.pal.Warning, "Model discovery warning: "+discErr.Error()) + "\n")
						}
						mp := NewModelEffortPickerScreen("Model ("+provLabel+")", models, efforts, d.modelLabel(), d.effortLabel(), true)
						mp.SetPalette(d.pal)
						d.screen = mp
						d.paintNow()
					})
				}()
			case *ModelEffortPickerScreen:
				fromSettings := d.modelPickFromSettings
				provID := d.pendingProviderID
				d.modelPickFromSettings = false
				d.pendingProviderID = ""
				d.pendingProviderLabel = ""
				d.statusLine = ""
				if !s.Cancelled() && s.SelectedModel() != "" {
					modelID := s.SelectedModel()
					effort := s.SelectedEffort()
					if d.cfg.OnModelEffortSelect != nil {
						if err := d.cfg.OnModelEffortSelect(provID, modelID, effort, fromSettings); err != nil {
							d.renderer.EmitScrollback(StyleText(d.pal.Error, "Model switch failed: "+err.Error()) + "\n")
						} else {
							msg := "Switched to " + provID + " / " + modelID
							if effort != "" {
								msg += " (effort: " + effort + ")"
							}
							if fromSettings {
								msg += " (saved as default)"
							}
							d.renderer.EmitScrollback(StyleText(d.pal.Success, msg) + "\n")
						}
					} else {
						target := modelID
						if provID != "" {
							target = provID + "/" + modelID
						}
						d.dispatchSlashInteractive(ctx, "/model "+target)
					}
				}
				if fromSettings {
					d.openSettingsScreen()
				}
			case *LoginScreen:
				if s.Saved() {
					d.renderer.EmitScrollback(StyleText(d.pal.Success, "Logged in to "+s.Provider()+" (saved to ~/.quartz/auth.json).") + "\n")
				}
			case *ThemePickerScreen:
				if !s.Cancelled() {
					d.SetTheme(s.SelectedTheme())
					d.renderer.EmitScrollback(StyleText(d.pal.Muted, "Theme set to "+d.theme) + "\n")
				}
			}
		}
		return
	}
	if d.modal != nil {
		d.modal.HandleEvent(ev)
		if d.modalKind == modalTheme && !d.modal.Done() {
			if active := d.modal.Active(); active != nil {
				d.pal = PaletteForName(active.ID)
				d.theme = d.pal.Name
			}
		}
		if d.modal.Done() {
			d.finishModal(ctx)
		}
		return
	}

	switch e := ev.(type) {
	case PasteEvent:
		d.statusLine = ""
		d.editor.InsertText(e.Text)
		d.refreshCompletions()
	case KeyEvent:
		d.handleKey(ctx, e)
	}
}

func (d *NativeDock) handleKey(ctx context.Context, ev KeyEvent) {
	switch ev.Key {
	case "ctrl+p", "ctrl+shift+p":
		d.clearCommandOutput()
		d.openCommandPalette()
		return
	case "ctrl+o":
		if d.lastTurnSummary != "" {
			d.setCommandOutput(d.lastTurnSummary)
		} else {
			d.setCommandOutput(StyleText(d.pal.Muted, "No completed turn to inspect yet."))
		}
		return
	case "pageup", "pagedown":
		if len(d.commandOutputLines) > 0 && d.lastCmdWindow != nil {
			if next, ok := d.lastCmdWindow.Scrolled(ev.Key); ok {
				d.commandOutputScroll = next
				return
			}
		}
	case "home", "end":
		if d.editor.Text() == "" && len(d.commandOutputLines) > 0 && d.lastCmdWindow != nil && d.lastCmdWindow.MaxOffset() > 0 {
			if next, ok := d.lastCmdWindow.Scrolled(ev.Key); ok {
				d.commandOutputScroll = next
				return
			}
		}
	case "ctrl+j", "shift+enter", "alt+enter":
		d.statusLine = ""
		d.editor.InsertNewline()
		d.refreshCompletions()
		return
	case "tab":
		if d.popup.Visible() {
			d.acceptCompletion()
			return
		}
	case "up":
		if d.popup.Visible() {
			d.popup.MoveUp()
			return
		}
		if d.editor.Text() == "" && len(d.commandOutputLines) > 0 && d.lastCmdWindow != nil && d.lastCmdWindow.MaxOffset() > 0 {
			if next, ok := d.lastCmdWindow.Scrolled("up"); ok {
				d.commandOutputScroll = next
				return
			}
		}
		if !d.editor.MoveUp() {
			if entry, ok := d.history.Prev(d.editor.Text()); ok {
				d.editor.SetText(entry)
				d.popup.Close()
			}
		}
		return
	case "down":
		if d.popup.Visible() {
			d.popup.MoveDown()
			return
		}
		if d.editor.Text() == "" && len(d.commandOutputLines) > 0 && d.lastCmdWindow != nil && d.lastCmdWindow.MaxOffset() > 0 {
			if next, ok := d.lastCmdWindow.Scrolled("down"); ok {
				d.commandOutputScroll = next
				return
			}
		}
		if !d.editor.MoveDown() {
			if entry, ok := d.history.Next(); ok {
				d.editor.SetText(entry)
				d.popup.Close()
			}
		}
		return
	case "enter":
		if d.popup.Visible() && d.popup.Selected() != nil {
			d.acceptCompletion()
			return
		}
		d.submitDraft(ctx)
		return
	case "ctrl+c":
		d.handleCtrlC()
		return
	case "ctrl+d":
		if d.editor.Text() == "" && !d.turnRunning {
			d.exiting = true
			return
		}
		d.editor.Delete()
		d.refreshCompletions()
		return
	case "escape":
		if d.popup.Visible() {
			d.popup.Close()
			return
		}
		if len(d.commandOutputLines) > 0 {
			d.clearCommandOutput()
			return
		}
		if d.turnRunning {
			d.abortTurn()
			return
		}
		d.statusLine = ""
		return
	}

	if d.editor.HandleEditEvent(ev) {
		d.statusLine = ""
		d.lastIdleCtrlC = time.Time{}
		d.refreshCompletions()
	}
}

func (d *NativeDock) handleCtrlC() {
	if d.turnRunning {
		d.abortTurn()
		return
	}
	if d.editor.Text() != "" {
		d.editor.Clear()
		d.popup.Close()
		d.statusLine = StyleText(d.pal.Muted, "Draft cleared.")
		d.lastIdleCtrlC = time.Time{}
		return
	}
	now := time.Now()
	if !d.lastIdleCtrlC.IsZero() && now.Sub(d.lastIdleCtrlC) <= doubleCtrlCWindow {
		d.exiting = true
		return
	}
	d.lastIdleCtrlC = now
	d.statusLine = StyleText(d.pal.Warning, "Press Ctrl+C again to exit")
}

func (d *NativeDock) abortTurn() {
	d.mu.Lock()
	cancel := d.turnCancel
	if d.turnRunning {
		d.aborting = true
		d.statusLine = StyleText(d.pal.Warning, "Aborting...")
	}
	d.mu.Unlock()
	if cancel != nil {
		cancel()
	}
}

func (d *NativeDock) textBeforeCursor() string {
	r := []rune(d.editor.Text())
	cur := d.editor.Cursor()
	if cur < 0 {
		cur = 0
	}
	if cur > len(r) {
		cur = len(r)
	}
	return string(r[:cur])
}

func (d *NativeDock) refreshCompletions() {
	if d.popup.IsSuppressed() {
		d.popup.Close()
		return
	}
	before := d.textBeforeCursor()
	if !IsCompletionTrigger(before) {
		d.popup.Close()
		return
	}
	d.popup.Update(before, d.engine.Complete(before))
}

func (d *NativeDock) acceptCompletion() {
	c := d.popup.Accept()
	if c == nil {
		return
	}
	end := len([]rune(d.textBeforeCursor()))
	if c.Start > end {
		return
	}
	d.editor.ReplaceRange(c.Start, end, c.Value)
	d.popup.Suppress()
}

func (d *NativeDock) openCommandPalette() {
	opts := []PickerOption{
		{ID: "/model", Label: "/model", Detail: "Switch the active model"},
		{ID: "/effort", Label: "/effort", Detail: "Set reasoning effort level"},
		{ID: "/settings", Label: "/settings", Detail: "Edit preferences and defaults"},
		{ID: "/theme", Label: "/theme", Detail: "Switch the TUI color theme"},
		{ID: "/login", Label: "/login", Detail: "Log in to an LLM provider"},
		{ID: "/logout", Label: "/logout", Detail: "Remove stored provider credentials"},
		{ID: "/continue", Label: "/continue", Detail: "Browse and resume saved sessions"},
		{ID: "/session", Label: "/session", Detail: "Switch or inspect the current session"},
		{ID: "/mcp", Label: "/mcp", Detail: "Inspect configured MCP servers"},
		{ID: "/jobs", Label: "/jobs", Detail: "View and manage background jobs"},
		{ID: "/usage", Label: "/usage", Detail: "Show token usage and cost"},
		{ID: "/compact", Label: "/compact", Detail: "Compact conversation context"},
		{ID: "/reset", Label: "/reset", Detail: "Start a fresh conversation"},
		{ID: "/diff", Label: "/diff", Detail: "Show git diff summary"},
		{ID: "/help", Label: "/help", Detail: "Show available commands and shortcuts"},
		{ID: "/exit", Label: "/exit", Detail: "Exit Quartz"},
	}
	d.modal = NewPickerModal("Command Palette", opts, "")
	d.modalKind = modalPalette
	d.popup.Close()
}

func (d *NativeDock) openSettingsScreen() {
	vals := DefaultSettingsValues()
	if d.cfg.LoadSettings != nil {
		vals = d.cfg.LoadSettings()
	}
	vals.Theme = d.theme
	if vals.DefaultModel == "" {
		vals.DefaultModel = d.modelLabel()
	}
	if vals.DefaultEffort == "" {
		vals.DefaultEffort = d.effortLabel()
	}
	d.screen = NewSettingsScreen(vals, d.cfg.SaveSettings, func(theme string) {
		d.SetTheme(theme)
	})
	d.popup.Close()
}

func (d *NativeDock) openLoginScreen() {
	var configured map[string]bool
	if d.cfg.ConfiguredProviders != nil {
		configured = d.cfg.ConfiguredProviders()
	}
	d.screen = NewLoginScreen(configured, d.cfg.SaveAuth)
	d.popup.Close()
}

func (d *NativeDock) openLogoutPicker() {
	var opts []PickerOption
	if d.cfg.ConfiguredProviders != nil {
		for p, ok := range d.cfg.ConfiguredProviders() {
			if ok {
				opts = append(opts, PickerOption{ID: p, Label: p, Detail: "api_key"})
			}
		}
	}
	if len(opts) == 0 {
		d.renderer.EmitScrollback(StyleText(d.pal.Muted, "No stored provider logins found in ~/.quartz/auth.json.") + "\n")
		return
	}
	d.modal = NewPickerModal("Log out from Provider", opts, "")
	d.modalKind = modalLogout
	d.popup.Close()
}

func (d *NativeDock) openJobsScreen() {
	d.screen = NewJobsScreen(d.cfg.BgManager, func(text string) {
		d.renderer.EmitScrollback(text + "\n")
	})
	d.popup.Close()
}

func (d *NativeDock) openMCPScreen() {
	var servers []MCPServerStatus
	if d.cfg.MCPServers != nil {
		servers = d.cfg.MCPServers()
	}
	d.screen = NewMCPScreen(servers)
	d.popup.Close()
}

func (d *NativeDock) openThemePicker() {
	d.prevPal = d.pal
	d.screen = NewThemePickerScreen(d.theme, func(name string) {
		d.pal = PaletteForName(name)
		d.theme = d.pal.Name
	})
	d.popup.Close()
}

func (d *NativeDock) openModelPicker(saveAsDefault bool) {
	if d.cfg.Providers != nil {
		d.modelPickFromSettings = saveAsDefault
		currentProvider := ""
		if d.cfg.LoadSettings != nil {
			currentProvider = d.cfg.LoadSettings().DefaultProvider
		}
		p := NewProviderPickerScreen(d.cfg.Providers(), currentProvider)
		p.SetPalette(d.pal)
		d.screen = p
		d.popup.Close()
		return
	}
	var opts []PickerOption
	if d.cfg.Models != nil {
		for _, m := range d.cfg.Models() {
			opts = append(opts, PickerOption{ID: m, Label: m})
		}
	}
	m := NewPickerModal("Select Model", opts, d.modelLabel())
	m.SetAllowCustom(true)
	d.modal = m
	d.modalKind = modalModel
	d.popup.Close()
}

func (d *NativeDock) openEffortPicker() {
	levels := []PickerOption{
		{ID: "low", Label: "low", Detail: "Fastest responses"},
		{ID: "medium", Label: "medium", Detail: "Balanced reasoning"},
		{ID: "high", Label: "high", Detail: "Deeper reasoning"},
		{ID: "xhigh", Label: "xhigh", Detail: "Extended reasoning"},
		{ID: "max", Label: "max", Detail: "Maximum effort"},
	}
	d.modal = NewPickerModal("Select Effort", levels, d.effortLabel())
	d.modalKind = modalEffort
	d.popup.Close()
}

func (d *NativeDock) openSessionsPicker() {
	var opts []PickerOption
	if d.cfg.Sessions != nil {
		opts = d.cfg.Sessions()
	}
	d.modal = NewPickerModal("Select Session", opts, d.sessionID())
	d.modalKind = modalSessions
	d.popup.Close()
}

func (d *NativeDock) finishModal(ctx context.Context) {
	kind := d.modalKind
	sel := d.modal.Selected()
	cancelled := d.modal.Cancelled()
	d.modal = nil
	d.modalKind = modalNone

	if cancelled || sel == nil {
		if kind == modalTheme {
			d.pal = d.prevPal
			d.theme = d.prevPal.Name
		}
		return
	}

	switch kind {
	case modalPalette:
		d.dispatchSlashInteractive(ctx, sel.ID)
	case modalTheme:
		d.SetTheme(sel.ID)
		d.renderer.EmitScrollback(StyleText(d.pal.Muted, "Theme set to "+d.theme) + "\n")
	case modalModel:
		d.dispatchSlashInteractive(ctx, "/model "+sel.ID)
	case modalEffort:
		d.dispatchSlashInteractive(ctx, "/effort "+sel.ID)
	case modalLogout:
		if d.cfg.DeleteAuth != nil {
			removed, err := d.cfg.DeleteAuth(sel.ID)
			if err != nil {
				d.renderer.EmitScrollback(StyleText(d.pal.Error, "Logout failed: "+err.Error()) + "\n")
			} else if removed {
				d.renderer.EmitScrollback(StyleText(d.pal.Success, "Logged out from "+sel.ID+".") + "\n")
			} else {
				d.renderer.EmitScrollback(StyleText(d.pal.Muted, "No stored credentials found for "+sel.ID+".") + "\n")
			}
		} else if d.cfg.HandleSlash != nil {
			_, out, shouldExit := d.cfg.HandleSlash("/logout " + sel.ID)
			if out != "" {
				d.renderer.EmitScrollback(out + "\n")
			}
			if shouldExit {
				d.exiting = true
			}
		}
	case modalSessions:
		if d.cfg.OnSelectSession != nil {
			if err := d.cfg.OnSelectSession(sel.ID); err != nil {
				d.renderer.EmitScrollback(StyleText(d.pal.Error, "Session switch failed: "+err.Error()) + "\n")
			} else {
				d.renderer.EmitScrollback(StyleText(d.pal.Muted, "Switched to session "+sel.ID) + "\n")
			}
		} else if d.cfg.HandleSlash != nil {
			_, out, shouldExit := d.cfg.HandleSlash("/resume " + sel.ID)
			if out != "" {
				d.renderer.EmitScrollback(out + "\n")
			}
			if shouldExit {
				d.exiting = true
			}
		}
	}
}

func (d *NativeDock) submitDraft(ctx context.Context) {
	raw := d.editor.Text()
	text := strings.TrimSpace(raw)
	if text == "" {
		return
	}
	if d.turnRunning {
		d.statusLine = StyleText(d.pal.Warning, "Turn running — press Ctrl+C to abort")
		return
	}

	d.editor.Clear()
	d.popup.Close()
	d.statusLine = ""
	d.lastIdleCtrlC = time.Time{}
	_ = d.history.Append(text)

	if cmd, ok := parseShellCommand(text); ok {
		d.runShellAsync(ctx, cmd)
		return
	}

	if strings.HasPrefix(text, "/") {
		d.dispatchSlashInteractive(ctx, text)
		return
	}

	d.clearCommandOutput()
	if d.cfg.RunTurn == nil {
		d.renderer.EmitScrollback(RenderUserPrompt(text, d.termWidth(), d.pal) + "\n")
		return
	}

	d.startTurn(ctx, text)
}

func (d *NativeDock) dispatchSlashInteractive(ctx context.Context, line string) {
	fields := strings.Fields(line)
	if len(fields) == 0 {
		return
	}
	cmd := strings.ToLower(fields[0])
	switch cmd {
	case "/theme":
		if len(fields) == 1 {
			d.openThemePicker()
			return
		}
		d.SetTheme(fields[1])
		d.renderer.EmitScrollback(StyleText(d.pal.Muted, "Theme set to "+d.theme) + "\n")
		return
	case "/model":
		if len(fields) == 1 && (d.cfg.Providers != nil || d.cfg.Models != nil) {
			d.openModelPicker(false)
			return
		}
	case "/effort":
		if len(fields) == 1 {
			d.openEffortPicker()
			return
		}
	case "/settings":
		if len(fields) == 1 {
			d.openSettingsScreen()
			return
		}
	case "/login":
		if len(fields) == 1 {
			d.openLoginScreen()
			return
		}
	case "/logout":
		if len(fields) == 1 {
			d.openLogoutPicker()
			return
		}
	case "/jobs":
		if len(fields) == 1 {
			d.openJobsScreen()
			return
		}
	case "/mcp":
		if len(fields) == 1 {
			d.openMCPScreen()
			return
		}
	case "/sessions", "/continue":
		if len(fields) == 1 && d.cfg.Sessions != nil {
			d.openSessionsPicker()
			return
		}
	case "/bg":
		out := d.handleBgCommand(fields[1:])
		d.setCommandOutput(out)
		return
	case "/help", "/?":
		d.setCommandOutput(d.helpText())
		return
	case "/exit", "/quit":
		d.exiting = true
		return
	}

	if d.cfg.HandleSlash != nil {
		handled, output, shouldExit := d.cfg.HandleSlash(line)
		if output != "" {
			if isBelowDockSlashCommand(cmd) {
				d.setCommandOutput(output)
			} else {
				d.clearCommandOutput()
				d.renderer.EmitScrollback(output + "\n")
			}
		}
		if shouldExit {
			d.exiting = true
			return
		}
		if handled {
			return
		}
	}
	if expanded, matched := core.ExpandSkillPrompt(line, d.cfg.HomeDir, d.cfg.Cwd); matched != "" {
		d.clearCommandOutput()
		if d.cfg.RunTurn == nil {
			d.renderer.EmitScrollback(RenderUserPrompt(line, d.termWidth(), d.pal) + "\n")
			return
		}
		d.startTurn(ctx, expanded)
		return
	}
	d.renderer.EmitScrollback(StyleText(d.pal.Muted, "Unknown command: "+cmd) + "\n")
}

func (d *NativeDock) handleSlashNonInteractive(line string) (handled bool, output string, shouldExit bool) {
	fields := strings.Fields(line)
	if len(fields) == 0 {
		return true, "", false
	}
	cmd := strings.ToLower(fields[0])
	switch cmd {
	case "/theme":
		if len(fields) >= 2 {
			d.SetTheme(fields[1])
			return true, "Theme set to " + d.theme, false
		}
		return true, "Active theme: " + d.theme + " (available: " + strings.Join(ThemeNames(), ", ") + ")", false
	case "/bg":
		return true, d.handleBgCommand(fields[1:]), false
	case "/help":
		return true, d.helpText(), false
	case "/exit", "/quit":
		return true, "", true
	}
	if d.cfg.HandleSlash != nil {
		return d.cfg.HandleSlash(line)
	}
	return false, "", false
}

func (d *NativeDock) handleBgCommand(args []string) string {
	if d.cfg.BgManager == nil {
		return StyleText(d.pal.Muted, "No background job manager configured.")
	}
	if len(args) >= 2 && args[0] == "kill" {
		if err := d.cfg.BgManager.Kill(args[1]); err != nil {
			return StyleText(d.pal.Error, "Kill failed: "+err.Error())
		}
		return StyleText(d.pal.Warning, "Killed job "+args[1])
	}
	jobs := d.cfg.BgManager.List()
	if len(jobs) == 0 {
		return StyleText(d.pal.Muted, "No background jobs.")
	}
	var b strings.Builder
	for _, j := range jobs {
		fmt.Fprintf(&b, "#%s  [%s]  pid:%d  exit:%d  %s\n", j.ID, j.Status, j.PID, j.ExitCode, firstLine(j.Command, 60))
	}
	return strings.TrimRight(b.String(), "\n")
}

func isBelowDockSlashCommand(cmd string) bool {
	switch cmd {
	case "/helpers", "/prompt", "/help", "/?", "/usage", "/status", "/todo", "/diff", "/trace", "/bg", "/scratch", "/schedule", "/cron":
		return true
	default:
		return false
	}
}

func (d *NativeDock) helpText() string {
	return strings.Join([]string{
		StyleText(d.pal.Primary, "Commands:"),
		"  /help       Show available commands and shortcuts",
		"  /model      Switch the active model",
		"  /effort     Set reasoning effort level",
		"  /settings   Edit preferences and defaults",
		"  /theme      Switch the TUI color theme",
		"  /login      Log in to an LLM provider",
		"  /logout     Remove stored provider credentials",
		"  /continue   Browse and resume saved sessions",
		"  /session    Switch or inspect the current session",
		"  /sessions   Browse and resume saved sessions",
		"  /rename     Rename the current session",
		"  /mcp        Inspect configured MCP servers",
		"  /jobs       View and manage background jobs",
		"  /helpers    Inspect built-in & custom REPL helpers",
		"  /prompt     Inspect the assembled system prompt",
		"  /usage      Show token usage and cost",
		"  /status     Show session & runtime status",
		"  /todo       Show or update task checklist",
		"  /compact    Compact conversation context",
		"  /reset      Start a fresh conversation",
		"  /diff       Show git diff summary",
		"  /trace      Inspect recent tool calls",
		"  /verbose    Toggle verbose tool output",
		"  /scratch    Show session scratch directory",
		"  /attach     Attach a file to the next prompt",
		"  /bg         Manage background shell jobs (/bg kill <id>)",
		"  /exit       Exit Quartz",
		"  !<cmd>      Run a local shell command",
		"  @file       Attach or mention a workspace file",
		"  Ctrl+P      Open command palette",
		"  Ctrl+O      Inspect last completed turn",
		"  Ctrl+C      Abort turn / clear draft / double Ctrl+C to exit",
	}, "\n")
}

func (d *NativeDock) runShellAsync(ctx context.Context, cmd string) {
	width := d.termWidth()
	d.renderer.EmitScrollback(StyleText(d.pal.Accent, "! "+cmd) + "\n")
	d.statusLine = StyleText(d.pal.Muted, "Running !"+firstLine(cmd, 40)+"...")
	go func() {
		out := d.runShellResult(ctx, cmd, width)
		d.postUI(func() {
			d.statusLine = ""
			d.renderer.EmitScrollback(out + "\n")
			d.paintNow()
		})
	}()
}

func (d *NativeDock) runShellSync(ctx context.Context, cmd string, width int) string {
	return StyleText(d.pal.Accent, "! "+cmd) + "\n" + d.runShellResult(ctx, cmd, width)
}

func (d *NativeDock) runShellResult(ctx context.Context, cmd string, _ int) string {
	if cmd == "" {
		return StyleText(d.pal.Muted, "Usage: !<command>")
	}
	cmdCtx, cancel := context.WithTimeout(ctx, shellCmdTimeout)
	defer cancel()

	c := exec.CommandContext(cmdCtx, "bash", "-c", cmd)
	if d.cfg.Cwd != "" {
		c.Dir = d.cfg.Cwd
	}
	c.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	c.Cancel = func() error {
		if c.Process != nil && c.Process.Pid > 0 {
			_ = syscall.Kill(-c.Process.Pid, syscall.SIGKILL)
		}
		return c.Process.Kill()
	}
	c.WaitDelay = 2 * time.Second

	stdout := newTailBuffer(shellCmdMaxBytes)
	stderr := newTailBuffer(shellCmdMaxBytes)
	c.Stdout = stdout
	c.Stderr = stderr
	err := c.Run()
	exitCode := 0
	if cmdCtx.Err() == context.DeadlineExceeded {
		return StyleText(d.pal.Error, fmt.Sprintf("Timed out after %s", shellCmdTimeout))
	}
	if err != nil {
		if ee, ok := err.(*exec.ExitError); ok {
			exitCode = ee.ExitCode()
		} else {
			return StyleText(d.pal.Error, "Error: "+err.Error())
		}
	}

	barStyle := d.pal.Muted
	if exitCode != 0 {
		barStyle = d.pal.Error
	}
	var lines []string
	if stdout.Truncated() {
		lines = append(lines, StyleText(barStyle, "│ ")+StyleText(d.pal.Muted, "... [stdout truncated to last 64 KiB]"))
	}
	for _, s := range splitNonEmpty(strings.TrimRight(stdout.String(), "\n")) {
		lines = append(lines, StyleText(barStyle, "│ ")+s)
	}
	if stderr.Truncated() {
		lines = append(lines, StyleText(barStyle, "│ ")+StyleText(d.pal.Muted, "... [stderr truncated to last 64 KiB]"))
	}
	for _, s := range splitNonEmpty(strings.TrimRight(stderr.String(), "\n")) {
		lines = append(lines, StyleText(barStyle, "│ ")+StyleText(d.pal.Error, s))
	}
	if len(lines) == 0 {
		if exitCode == 0 {
			return StyleText(d.pal.Muted, "(no output)")
		}
		return StyleText(d.pal.Error, fmt.Sprintf("Exited with code %d", exitCode))
	}
	if exitCode != 0 {
		lines = append(lines, StyleText(barStyle, "│ ")+StyleText(d.pal.Error, fmt.Sprintf("exit %d", exitCode)))
	}
	return strings.Join(lines, "\n")
}

type tailBuffer struct {
	mu        sync.Mutex
	max       int
	buf       []byte
	truncated bool
}

func newTailBuffer(maxBytes int) *tailBuffer {
	return &tailBuffer{max: maxBytes}
}

func (t *tailBuffer) Write(p []byte) (int, error) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.max <= 0 {
		return len(p), nil
	}
	t.buf = append(t.buf, p...)
	if len(t.buf) > t.max {
		t.truncated = true
		excess := len(t.buf) - t.max
		t.buf = append([]byte(nil), t.buf[excess:]...)
	}
	return len(p), nil
}

func (t *tailBuffer) String() string {
	t.mu.Lock()
	defer t.mu.Unlock()
	return string(t.buf)
}

func (t *tailBuffer) Truncated() bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.truncated
}

func (d *NativeDock) startTurn(ctx context.Context, input string) {
	width := d.termWidth()
	d.renderer.EmitScrollback(RenderUserPrompt(input, width, d.pal) + "\n")

	turnCtx, cancel := context.WithCancel(ctx)
	d.mu.Lock()
	d.turnRunning = true
	d.aborting = false
	d.turnStart = time.Now()
	d.turnCancel = cancel
	d.progressLabel = "thinking"
	d.mu.Unlock()

	var streamMu sync.Mutex
	var streamBuf strings.Builder
	obs := &core.TurnObserver{
		OnStatus: func(label string) {
			d.postUI(func() {
				d.progressLabel = label
			})
		},
		OnThinkingDelta: func(delta string) {
			if delta == "" {
				return
			}
			d.postUI(func() {
				if d.progressLabel == "" || d.progressLabel == "thinking" {
					d.progressLabel = "thinking..."
				}
			})
		},
		OnTextDelta: func(delta string) {
			if delta == "" {
				return
			}
			streamMu.Lock()
			streamBuf.WriteString(delta)
			snippet := lastNonEmptyLine(streamBuf.String(), 48)
			streamMu.Unlock()
			if snippet != "" {
				d.postUI(func() {
					d.progressLabel = snippet
				})
			}
		},
		OnToolCall: func(toolCallID, input string) {
			d.postUI(func() {
				d.progressLabel = "running " + toolCallID
				d.renderer.EmitScrollback(RenderToolCall(toolCallID, firstLine(input, 100), d.pal) + "\n")
				d.paintNow()
			})
		},
		OnToolResult: func(toolCallID string, res core.CellResult) {
			summary := res.Stdout
			if !res.OK && res.Stderr != "" {
				summary = res.Stderr
			}
			d.postUI(func() {
				d.renderer.EmitScrollback(RenderToolResult(res.OK, firstLine(summary, 100), d.pal) + "\n")
				d.paintNow()
			})
		},
	}

	go func() {
		resp, err := d.cfg.RunTurn(turnCtx, input, obs)
		cancel()
		elapsed := time.Since(d.turnStart)
		d.postUIBlocking(func() {
			d.mu.Lock()
			wasAbort := d.aborting || turnCtx.Err() != nil
			d.turnRunning = false
			d.aborting = false
			d.turnCancel = nil
			d.progressLabel = ""
			d.mu.Unlock()

			switch {
			case wasAbort:
				d.renderer.EmitScrollback(StyleText(d.pal.Warning, "Aborted.") + "\n")
			case err != nil:
				d.renderer.EmitScrollback(StyleText(d.pal.Error, "Error: "+err.Error()) + "\n")
			default:
				if strings.TrimSpace(resp) != "" {
					d.renderer.EmitScrollback(FormatMarkdown(resp, d.termWidth(), d.pal) + "\n")
				}
				d.renderer.EmitScrollback(StyleText(d.pal.Muted, "done in "+FormatDuration(elapsed)) + "\n")
				d.lastTurnSummary = fmt.Sprintf(
					"Last turn (%s)\nPrompt: %s\n\nResponse:\n%s",
					FormatDuration(elapsed),
					firstLine(input, 120),
					strings.TrimSpace(resp),
				)
			}
			d.paintNow()
		})
	}()
}

func parseShellCommand(line string) (string, bool) {
	if !strings.HasPrefix(line, "!") {
		return "", false
	}
	return strings.TrimSpace(line[1:]), true
}

func messageText(m core.Message) string {
	if m.Content != "" {
		return m.Content
	}
	var parts []string
	for _, p := range m.Parts {
		if p.Text != "" {
			parts = append(parts, p.Text)
		}
	}
	return strings.Join(parts, "\n")
}

func isHarnessNotice(text string) bool {
	t := strings.TrimLeft(text, " \t\r\n")
	return strings.HasPrefix(t, "[bash-done") ||
		strings.HasPrefix(t, "[bash-tick") ||
		strings.HasPrefix(t, "[bash-status") ||
		strings.HasPrefix(t, "[cron") ||
		strings.HasPrefix(t, "[meter")
}

func firstLine(s string, maxLen int) string {
	s = strings.TrimSpace(s)
	if idx := strings.IndexByte(s, '\n'); idx >= 0 {
		s = s[:idx]
	}
	return truncateRunes(s, maxLen)
}

func lastNonEmptyLine(s string, maxLen int) string {
	lines := strings.Split(strings.ReplaceAll(s, "\r\n", "\n"), "\n")
	for i := len(lines) - 1; i >= 0; i-- {
		if t := strings.TrimSpace(lines[i]); t != "" {
			return truncateRunes(t, maxLen)
		}
	}
	return ""
}

func truncateRunes(s string, maxLen int) string {
	if maxLen <= 0 {
		return s
	}
	r := []rune(s)
	if len(r) <= maxLen {
		return s
	}
	if maxLen <= 3 {
		return string(r[:maxLen])
	}
	return string(r[:maxLen-3]) + "..."
}

func splitNonEmpty(s string) []string {
	if s == "" {
		return nil
	}
	return strings.Split(s, "\n")
}
