package tui

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestChromePalettes(t *testing.T) {
	want := []string{
		"quartz-ansi",
		"quartz-ansi-light",
		"quartz-teal",
		"quartz-blue",
		"quartz-violet",
		"quartz-rose",
		"quartz-amber",
		"quartz-emerald",
		"quartz-mono",
		"ansi-dark",
		"ansi-light",
		"catppuccin-latte",
		"catppuccin-mocha",
		"dracula",
		"gruvbox",
		"monokai",
		"nord",
		"rose-pine",
		"solarized-dark",
		"solarized-light",
		"tokyo-night",
	}
	got := ThemeNames()
	if len(got) != len(want) {
		t.Fatalf("ThemeNames() len = %d, want %d (%v)", len(got), len(want), got)
	}
	for i, name := range want {
		if got[i] != name {
			t.Errorf("ThemeNames()[%d] = %q, want %q", i, got[i], name)
		}
		p := PaletteForName(name)
		if p.Name != name {
			t.Errorf("PaletteForName(%q).Name = %q", name, p.Name)
		}
		if p.Brand == "" || p.Primary == "" || p.Secondary == "" || p.Accent == "" ||
			p.Muted == "" || p.Success == "" || p.Warning == "" || p.Error == "" ||
			p.Reset == "" || p.Inverse == "" {
			t.Errorf("PaletteForName(%q) has empty ANSI role: %+v", name, p)
		}
		swatch := SwatchANSI(name)
		if !strings.Contains(swatch, "■") || !strings.Contains(swatch, p.Accent) {
			t.Errorf("SwatchANSI(%q) = %q, want accented ■", name, swatch)
		}
	}

	// Terminal palette classification matches Python palette.py.
	for _, name := range []string{"quartz-ansi", "quartz-ansi-light", "ansi-dark", "ansi-light"} {
		if !UsesTerminalPalette(name) {
			t.Errorf("UsesTerminalPalette(%q) = false, want true", name)
		}
	}
	for _, name := range []string{"quartz-teal", "catppuccin-mocha", "catppuccin-latte", "dracula", "tokyo-night"} {
		if UsesTerminalPalette(name) {
			t.Errorf("UsesTerminalPalette(%q) = true, want false", name)
		}
	}

	// Unknown theme falls back to quartz-ansi.
	fallback := PaletteForName("does-not-exist")
	if fallback.Name != DefaultTheme {
		t.Errorf("fallback Name = %q, want %q", fallback.Name, DefaultTheme)
	}

	// Named truecolor theme uses 38;2; escape sequences.
	teal := PaletteForName("quartz-teal")
	if !strings.Contains(teal.Primary, "38;2;45;212;191m") {
		t.Errorf("quartz-teal Primary = %q, want #2dd4bf truecolor", teal.Primary)
	}
	mocha := PaletteForName("catppuccin-mocha")
	if !strings.Contains(mocha.Primary, "38;2;137;180;250m") {
		t.Errorf("catppuccin-mocha Primary = %q, want #89b4fa truecolor", mocha.Primary)
	}
	latte := PaletteForName("catppuccin-latte")
	if !strings.Contains(latte.Primary, "38;2;30;102;245m") {
		t.Errorf("catppuccin-latte Primary = %q, want #1e66f5 truecolor", latte.Primary)
	}

	// StyleText and CellWidth.
	styled := StyleText(teal.Accent, "hello 世界")
	if !strings.HasPrefix(styled, teal.Accent) || !strings.HasSuffix(styled, teal.Reset) {
		t.Errorf("StyleText did not wrap properly: %q", styled)
	}
	if w := CellWidth(styled); w != 10 {
		t.Errorf("CellWidth(%q) = %d, want 10 (5 + 1 + 2*2)", styled, w)
	}
	if w := CellWidth(StyleText(teal.Muted, "─")); w != 1 {
		t.Errorf("CellWidth(box drawing) = %d, want 1", w)
	}
	if c := ClipCells("abcdef", 3); c != "abc" {
		t.Errorf("ClipCells = %q, want %q", c, "abc")
	}
}

func TestChromeBannerAndGitHead(t *testing.T) {
	pal := PaletteForName("quartz-teal")

	// Regular .git/HEAD repo.
	repo := t.TempDir()
	gitDir := filepath.Join(repo, ".git")
	if err := os.MkdirAll(gitDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(gitDir, "HEAD"), []byte("ref: refs/heads/feat/tui-go\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := BranchFor(repo); got != "feat/tui-go" {
		t.Fatalf("BranchFor(repo) = %q, want %q", got, "feat/tui-go")
	}

	// Linked worktree .git file.
	wt := t.TempDir()
	realGitDir := t.TempDir()
	if err := os.WriteFile(filepath.Join(realGitDir, "HEAD"), []byte("ref: refs/heads/wt-branch\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(wt, ".git"), []byte("gitdir: "+realGitDir+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := BranchFor(wt); got != "wt-branch" {
		t.Fatalf("BranchFor(wt) = %q, want %q", got, "wt-branch")
	}

	// Full-width banner layout with bg count.
	state := BannerState{
		Model:            "gpt-5",
		Effort:           "high",
		Cwd:              repo,
		PromptTokens:     12400,
		MaxContextTokens: 1_000_000,
		BgCount:          2,
	}
	const width = 100
	banner := FormatBanner(state, width, pal)
	plain := StripANSI(banner)
	if w := CellWidth(banner); w != width {
		t.Errorf("banner width = %d, want %d; plain=%q", w, width, plain)
	}
	for _, sub := range []string{"feat/tui-go", "gpt-5", "high", "12.4k/1.0M", "2 bg"} {
		if !strings.Contains(plain, sub) {
			t.Errorf("banner plain %q missing %q", plain, sub)
		}
	}

	// Narrow banner truncates left with ellipsis and stays within width.
	narrow := FormatBanner(BannerState{
		Model:            "claude-sonnet-4",
		Effort:           "medium",
		Cwd:              "/very/long/nested/workspace/directory/path/for/quartz",
		PromptTokens:     500,
		MaxContextTokens: 200_000,
		Branch:           "feature-branch",
	}, 48, pal)
	narrowPlain := StripANSI(narrow)
	if w := CellWidth(narrow); w > 48 {
		t.Errorf("narrow banner width = %d > 48; plain=%q", w, narrowPlain)
	}
	if !strings.Contains(narrowPlain, "…") {
		t.Errorf("narrow banner %q should contain ellipsis", narrowPlain)
	}
	if !strings.Contains(narrowPlain, "claude-sonnet-4") {
		t.Errorf("narrow banner %q should preserve model", narrowPlain)
	}

	// Fresh session: PromptTokens == 0 omits token counter even when MaxContextTokens > 0.
	freshBanner := StripANSI(FormatBanner(BannerState{
		Model:            "muse-ember-1.1",
		Effort:           "max",
		Cwd:              "/tmp/proj",
		Branch:           "main",
		PromptTokens:     0,
		MaxContextTokens: 128000,
	}, 80, pal))
	if strings.Contains(freshBanner, "0/128.0k") || strings.Contains(freshBanner, "128.0k") {
		t.Errorf("fresh banner should omit token counter when PromptTokens == 0: %q", freshBanner)
	}
	if !strings.Contains(freshBanner, "muse-ember-1.1 · max") {
		t.Errorf("fresh banner missing model · effort: %q", freshBanner)
	}
	if !strings.HasSuffix(freshBanner, " ") {
		t.Errorf("fresh banner should keep 1-column trailing safety margin: %q", freshBanner)
	}
	if w := CellWidth(freshBanner); w > 80 {
		t.Errorf("fresh banner width = %d > 80: %q", w, freshBanner)
	}

	// Token compact formatter.
	if got := FormatTokensCompact(0); got != "0" {
		t.Errorf("FormatTokensCompact(0) = %q", got)
	}
	if got := FormatTokensCompact(500); got != "500" {
		t.Errorf("FormatTokensCompact(500) = %q", got)
	}
	if got := FormatTokensCompact(12400); got != "12.4k" {
		t.Errorf("FormatTokensCompact(12400) = %q", got)
	}
	if got := FormatTokensCompact(1_000_000); got != "1.0M" {
		t.Errorf("FormatTokensCompact(1M) = %q", got)
	}
}

func TestChromeComposeDockFrameVariants(t *testing.T) {
	pal := PaletteForName("quartz-blue")
	banner := BannerState{
		Model:            "gpt-5",
		Effort:           "high",
		Cwd:              "/tmp/proj",
		Branch:           "main",
		PromptTokens:     1200,
		MaxContextTokens: 128000,
	}

	// Empty input: top divider, input placeholder, bottom divider, banner (4 lines).
	emptyFrame := ComposeDockFrame(DockFrameState{
		Banner: banner,
	}, 80, pal)
	if len(emptyFrame.Lines) != 4 {
		t.Fatalf("empty frame lines = %d, want 4", len(emptyFrame.Lines))
	}
	if got := StripANSI(emptyFrame.Lines[1]); !strings.Contains(got, "› Ask anything") {
		t.Errorf("expected '› ' prompt glyph + placeholder in input row, got %q", got)
	}
	if emptyFrame.CursorRow != 1 || emptyFrame.CursorCol != 2 {
		t.Errorf("empty cursor = (%d,%d), want (1,2)", emptyFrame.CursorRow, emptyFrame.CursorCol)
	}

	// Completion popup renders BELOW input box lines and ABOVE bottom divider.
	compOnly := ComposeDockFrame(DockFrameState{
		Completions: []CompletionItem{
			{Value: "/model", Display: "/model", Meta: "switch model"},
			{Value: "/help", Display: "/help", Meta: "show help"},
		},
		SelectedIdx: 0,
		InputLines:  []string{"/"},
		CursorRow:   0,
		CursorCol:   1,
		Banner:      banner,
	}, 80, pal)
	// Lines: [0]=top divider, [1]=input line, [2]=comp 0, [3]=comp 1, [4]=bottom divider, [5]=banner
	if len(compOnly.Lines) != 6 {
		t.Fatalf("compOnly lines = %d, want 6", len(compOnly.Lines))
	}
	if compOnly.EditorTop != 1 || compOnly.CursorRow != 1 || compOnly.CursorCol != 3 {
		t.Errorf("compOnly cursor=(%d,%d) editorTop=%d, want (1,3) editorTop=1", compOnly.CursorRow, compOnly.CursorCol, compOnly.EditorTop)
	}
	if !strings.HasPrefix(StripANSI(compOnly.Lines[0]), "───") {
		t.Errorf("line 0 should be top divider, got %q", StripANSI(compOnly.Lines[0]))
	}
	if !strings.Contains(StripANSI(compOnly.Lines[1]), "› /") {
		t.Errorf("line 1 should be input row, got %q", StripANSI(compOnly.Lines[1]))
	}
	if !strings.Contains(StripANSI(compOnly.Lines[2]), "/model") || !strings.Contains(StripANSI(compOnly.Lines[3]), "/help") {
		t.Errorf("completion rows should be below input box (lines 2..3), got %q / %q", StripANSI(compOnly.Lines[2]), StripANSI(compOnly.Lines[3]))
	}
	if !strings.HasPrefix(StripANSI(compOnly.Lines[4]), "───") {
		t.Errorf("line 4 should be bottom divider, got %q", StripANSI(compOnly.Lines[4]))
	}

	// Multi-line input + progress + completion popup (>8 items shows overflow).
	comps := make([]CompletionItem, 10)
	for i := range comps {
		comps[i] = CompletionItem{
			Value:   "/cmd" + itoa(i),
			Display: "/cmd" + itoa(i),
			Meta:    "desc " + itoa(i),
		}
	}
	frame := ComposeDockFrame(DockFrameState{
		ProgressLine: RenderProgressLine("⠋", "Thinking...", 3*time.Second, pal),
		Completions:  comps,
		SelectedIdx:  2,
		TurnRunning:  true,
		InputLines:   []string{"hello", "world"},
		CursorRow:    1,
		CursorCol:    5,
		Banner:       banner,
	}, 80, pal)

	joined := strings.Join(frame.Lines, "\n")
	if !strings.Contains(joined, pal.Inverse) {
		t.Errorf("selected completion row should contain inverse ANSI sequence")
	}
	// Verify selected row is full-width padded.
	foundFullWidthSel := false
	for _, ln := range frame.Lines {
		if strings.Contains(ln, pal.Inverse) {
			if CellWidth(ln) != 80 {
				t.Errorf("selected completion row width = %d, want 80: %q", CellWidth(ln), StripANSI(ln))
			}
			foundFullWidthSel = true
		}
	}
	if !foundFullWidthSel {
		t.Errorf("did not find selected completion row with inverse style")
	}
	if !strings.Contains(StripANSI(joined), "↓ 2 more") {
		t.Errorf("completion popup with 10 items should show '↓ 2 more' overflow hint, got:\n%s", StripANSI(joined))
	}
	if !strings.Contains(StripANSI(joined), "working") {
		t.Errorf("top divider should contain 'working' when TurnRunning")
	}
	if frame.CursorRow != frame.EditorTop+1 || frame.CursorCol != 7 {
		t.Errorf("multi-line cursor = (%d,%d), want (%d,7)", frame.CursorRow, frame.CursorCol, frame.EditorTop+1)
	}

	// Modal overlay lines appear above top divider.
	modalFrame := ComposeDockFrame(DockFrameState{
		ModalLines: []string{"Select theme:", "> quartz-teal"},
		Banner:     banner,
	}, 80, pal)
	if !strings.Contains(StripANSI(strings.Join(modalFrame.Lines, "\n")), "Select theme:") {
		t.Errorf("modal lines missing from frame")
	}
}

func TestChromeInlineRenderer(t *testing.T) {
	var buf bytes.Buffer
	r := NewInlineRenderer(&buf)
	pal := PaletteForName("quartz-ansi")

	frame := ComposeDockFrame(DockFrameState{
		InputLines: []string{"hi"},
		CursorRow:  0,
		CursorCol:  2,
		Banner: BannerState{
			Model:  "gpt-5",
			Cwd:    "/tmp/p",
			Branch: "main",
		},
	}, 60, pal)

	r.PaintDock(frame)
	out := buf.String()
	if !strings.Contains(out, syncBegin) || !strings.Contains(out, syncEnd) {
		t.Errorf("PaintDock missing synchronized output markers")
	}
	if !strings.Contains(out, hideCursor) || !strings.Contains(out, showCursor) {
		t.Errorf("PaintDock missing cursor hide/show markers")
	}
	if r.PaintedHeight() != len(frame.Lines) {
		t.Errorf("PaintedHeight = %d, want %d", r.PaintedHeight(), len(frame.Lines))
	}
	if r.CursorRow() != frame.CursorRow {
		t.Errorf("CursorRow = %d, want %d", r.CursorRow(), frame.CursorRow)
	}

	// EmitScrollback erases dock, writes text, repaints dock.
	buf.Reset()
	r.EmitScrollback("SCROLLBACK_ENTRY")
	emitted := buf.String()
	if !strings.Contains(emitted, "\x1b[J") {
		t.Errorf("EmitScrollback should clear dock with \\x1b[J")
	}
	if !strings.Contains(emitted, "SCROLLBACK_ENTRY\n") {
		t.Errorf("EmitScrollback missing scrollback text")
	}
	if !strings.Contains(emitted, "gpt-5") {
		t.Errorf("EmitScrollback should repaint dock banner")
	}

	// EraseDock clears painted height.
	buf.Reset()
	r.EraseDock()
	if !strings.Contains(buf.String(), "\x1b[J") {
		t.Errorf("EraseDock should clear with \\x1b[J")
	}
	if r.PaintedHeight() != 0 {
		t.Errorf("PaintedHeight after EraseDock = %d, want 0", r.PaintedHeight())
	}

	// Clear after repaint resets everything.
	r.PaintDock(frame)
	buf.Reset()
	r.Clear()
	if r.PaintedHeight() != 0 {
		t.Errorf("PaintedHeight after Clear = %d, want 0", r.PaintedHeight())
	}
	if !strings.Contains(buf.String(), showCursor) {
		t.Errorf("Clear should show cursor")
	}
}

func TestChromeMarkdownAndTurnView(t *testing.T) {
	pal := PaletteForName("quartz-violet")
	md := strings.Join([]string{
		"# Title",
		"A **bold** and *italic* line with `code`.",
		"- item one",
		"- item two",
		"---",
		"```go",
		"fmt.Println(1)",
		"```",
	}, "\n")
	rendered := FormatMarkdown(md, 60, pal)
	plain := StripANSI(rendered)
	for _, want := range []string{"Title", "bold", "italic", "code", "• item one", "───", "go", "│ fmt.Println(1)"} {
		if !strings.Contains(plain, want) {
			t.Errorf("markdown plain missing %q:\n%s", want, plain)
		}
	}

	up := StripANSI(RenderUserPrompt("hello\nworld", 60, pal))
	if !strings.Contains(up, "❯ hello") || !strings.Contains(up, "  world") {
		t.Errorf("RenderUserPrompt unexpected: %q", up)
	}
	tc := StripANSI(RenderToolCall("bash", "echo hi", pal))
	if !strings.Contains(tc, "│ bash") || !strings.Contains(tc, "│ echo hi") {
		t.Errorf("RenderToolCall unexpected: %q", tc)
	}
	trOk := StripANSI(RenderToolResult(true, "hi", pal))
	trErr := RenderToolResult(false, "boom", pal)
	if !strings.Contains(trOk, "│ out") {
		t.Errorf("RenderToolResult(true) unexpected: %q", trOk)
	}
	if !strings.Contains(trErr, pal.Error) || !strings.Contains(StripANSI(trErr), "│ error") {
		t.Errorf("RenderToolResult(false) unexpected: %q", trErr)
	}
	pl := StripANSI(RenderProgressLine("⠋", "Working...", 65*time.Second, pal))
	if !strings.Contains(pl, "⠋ Working... 1m 5s") {
		t.Errorf("RenderProgressLine unexpected: %q", pl)
	}
	wh := StripANSI(RenderWelcomeHeader("1.2.3", "gpt-5", "/tmp/x", "abc123", pal))
	for _, want := range []string{"Quartz v1.2.3", "gpt-5", "/tmp/x", "abc123"} {
		if !strings.Contains(wh, want) {
			t.Errorf("RenderWelcomeHeader missing %q: %q", want, wh)
		}
	}
	if FormatDuration(400*time.Millisecond) != "0.4s" || FormatDuration(65*time.Second) != "1m 5s" {
		t.Errorf("FormatDuration unexpected values")
	}
	if SpinnerFrame(0) == "" {
		t.Errorf("SpinnerFrame(0) empty")
	}
}

func TestThemePickerScreen(t *testing.T) {
	var previewed []string
	picker := NewThemePickerScreen("quartz-ansi", func(name string) {
		previewed = append(previewed, name)
	})

	lines, _, _ := picker.RenderWithCursor(80)
	plain := StripANSI(strings.Join(lines, "\n"))
	for _, want := range []string{
		"Theme",
		"› user prompt · model · effort",
		"■ quartz-ansi",
		"terminal palette",
		"↓ ",
		"more",
		"Keyboard: ↑/↓ Preview  enter Select  esc Revert",
	} {
		if !strings.Contains(plain, want) {
			t.Errorf("ThemePickerScreen render missing %q:\n%s", want, plain)
		}
	}

	// Move down calls live preview immediately.
	picker.HandleEvent(KeyEvent{Key: "down"})
	if len(previewed) != 1 || previewed[0] != "quartz-ansi-light" {
		t.Fatalf("after down previewed = %v, want [quartz-ansi-light]", previewed)
	}

	// Jump to end shows ↑ N more indicator.
	picker.HandleEvent(KeyEvent{Key: "end"})
	endLines, _, _ := picker.RenderWithCursor(80)
	endPlain := StripANSI(strings.Join(endLines, "\n"))
	if !strings.Contains(endPlain, "↑ ") {
		t.Errorf("ThemePickerScreen at end should show '↑ N more':\n%s", endPlain)
	}

	// Escape reverts to original theme.
	picker.HandleEvent(KeyEvent{Key: "escape"})
	if !picker.Done() || !picker.Cancelled() {
		t.Fatalf("expected Done=true Cancelled=true after escape")
	}
	if picker.SelectedTheme() != "" {
		t.Errorf("SelectedTheme after escape = %q, want empty", picker.SelectedTheme())
	}
	if previewed[len(previewed)-1] != "quartz-ansi" {
		t.Errorf("last preview after escape = %q, want original quartz-ansi", previewed[len(previewed)-1])
	}

	// Enter confirms selected theme.
	picker2 := NewThemePickerScreen("quartz-ansi", nil)
	picker2.HandleEvent(KeyEvent{Key: "down"})
	picker2.HandleEvent(KeyEvent{Key: "down"})
	picker2.HandleEvent(KeyEvent{Key: "enter"})
	if !picker2.Done() || picker2.Cancelled() {
		t.Fatalf("expected Done=true Cancelled=false after enter")
	}
	if picker2.SelectedTheme() != "quartz-teal" {
		t.Errorf("SelectedTheme = %q, want quartz-teal", picker2.SelectedTheme())
	}
}

func TestThemeSettingsAgentsProfiles(t *testing.T) {
	vals := DefaultSettingsValues()
	vals.AgentsProfile = "default"
	vals.AgentsProfiles = []string{"default", "frontier", "off"}

	var saved SettingsValues
	s := NewSettingsScreen(vals, func(v SettingsValues) error {
		saved = v
		return nil
	}, nil)

	// Move to Agents Profile row (index 1).
	s.HandleEvent(KeyEvent{Key: "down"})
	lines, _, _ := s.RenderWithCursor(90)
	plain := StripANSI(strings.Join(lines, "\n"))
	if !strings.Contains(plain, "Global ~/.quartz/AGENTS.md profile (default, AGENTS.<name>.md, or off).") {
		t.Errorf("SettingsScreen missing updated AGENTS profile description:\n%s", plain)
	}

	s.HandleEvent(KeyEvent{Key: "right"})
	if saved.AgentsProfile != "frontier" {
		t.Fatalf("after right AgentsProfile = %q, want frontier", saved.AgentsProfile)
	}
	s.HandleEvent(KeyEvent{Key: "right"})
	if saved.AgentsProfile != "off" {
		t.Fatalf("after 2nd right AgentsProfile = %q, want off", saved.AgentsProfile)
	}
	s.HandleEvent(KeyEvent{Key: "right"})
	if saved.AgentsProfile != "default" {
		t.Fatalf("after wrap AgentsProfile = %q, want default", saved.AgentsProfile)
	}
}
