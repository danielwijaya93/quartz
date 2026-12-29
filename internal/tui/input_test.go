package tui

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestInputKeyDecoder(t *testing.T) {
	t.Run("CSI navigation and modifiers", func(t *testing.T) {
		d := NewKeyDecoder()
		cases := []struct {
			seq   string
			key   string
			ctrl  bool
			alt   bool
			shift bool
		}{
			{"\x1b[A", "up", false, false, false},
			{"\x1b[B", "down", false, false, false},
			{"\x1b[C", "right", false, false, false},
			{"\x1b[D", "left", false, false, false},
			{"\x1b[H", "home", false, false, false},
			{"\x1b[F", "end", false, false, false},
			{"\x1b[Z", "shift+tab", false, false, true},
			{"\x1b[3~", "delete", false, false, false},
			{"\x1b[5~", "pageup", false, false, false},
			{"\x1b[6~", "pagedown", false, false, false},
			{"\x1bOA", "up", false, false, false},
			{"\x1b[13;2u", "shift+enter", false, false, true},
			{"\x1b[80;6u", "ctrl+shift+p", true, false, true},
			{"\x1b[112;6u", "ctrl+shift+p", true, false, true},
			{"\x1b\r", "alt+enter", false, true, false},
			{"\x1b\x7f", "alt+backspace", false, true, false},
			{"\x01", "ctrl+a", true, false, false},
			{"\x03", "ctrl+c", true, false, false},
			{"\x04", "ctrl+d", true, false, false},
			{"\x05", "ctrl+e", true, false, false},
			{"\x0b", "ctrl+k", true, false, false},
			{"\x10", "ctrl+p", true, false, false},
			{"\x12", "ctrl+r", true, false, false},
			{"\x15", "ctrl+u", true, false, false},
			{"\x17", "ctrl+w", true, false, false},
			{"\x7f", "backspace", false, false, false},
			{"\r", "enter", false, false, false},
			{"\t", "tab", false, false, false},
		}
		for _, tc := range cases {
			evs := d.Feed([]byte(tc.seq))
			if len(evs) != 1 {
				t.Fatalf("seq %q: expected 1 event, got %d (%#v)", tc.seq, len(evs), evs)
			}
			ke, ok := evs[0].(KeyEvent)
			if !ok {
				t.Fatalf("seq %q: expected KeyEvent, got %T", tc.seq, evs[0])
			}
			if ke.Key != tc.key || ke.Ctrl != tc.ctrl || ke.Alt != tc.alt || ke.Shift != tc.shift {
				t.Fatalf("seq %q: got %+v, want key=%q ctrl=%v alt=%v shift=%v",
					tc.seq, ke, tc.key, tc.ctrl, tc.alt, tc.shift)
			}
		}
	})

	t.Run("UTF-8 split across chunks", func(t *testing.T) {
		d := NewKeyDecoder()
		raw := []byte("hé")
		var got []rune
		for _, b := range raw {
			for _, ev := range d.Feed([]byte{b}) {
				ke := ev.(KeyEvent)
				got = append(got, ke.Rune)
			}
		}
		if string(got) != "hé" {
			t.Fatalf("got %q, want %q", string(got), "hé")
		}
	})

	t.Run("pending escape flush", func(t *testing.T) {
		d := NewKeyDecoder()
		evs := d.Feed([]byte{0x1b})
		if len(evs) != 0 || !d.HasPendingEscape() {
			t.Fatalf("expected pending escape, got evs=%v pending=%v", evs, d.HasPendingEscape())
		}
		flushed := d.FlushEscape()
		if len(flushed) != 1 || flushed[0].(KeyEvent).Key != "escape" {
			t.Fatalf("unexpected flush result: %#v", flushed)
		}
		if d.HasPendingEscape() {
			t.Fatal("pending escape should be cleared after flush")
		}
	})

	t.Run("bracketed paste split and normalized", func(t *testing.T) {
		d := NewKeyDecoder()
		var got []InputEvent
		got = append(got, d.Feed([]byte("\x1b[200~line1\r\nlin"))...)
		got = append(got, d.Feed([]byte("e2\rline3\x1b[201~x"))...)
		if len(got) != 2 {
			t.Fatalf("expected 2 events, got %d (%#v)", len(got), got)
		}
		pe, ok := got[0].(PasteEvent)
		if !ok || pe.Text != "line1\nline2\nline3" {
			t.Fatalf("unexpected paste event: %#v", got[0])
		}
		ke, ok := got[1].(KeyEvent)
		if !ok || ke.Key != "x" || ke.Rune != 'x' {
			t.Fatalf("unexpected trailing key event: %#v", got[1])
		}
	})

	t.Run("kitty release ignored and osc discarded", func(t *testing.T) {
		d := NewKeyDecoder()
		evs := d.Feed([]byte("\x1b[97;1:3u\x1b]0;title\x07ok"))
		if len(evs) != 2 {
			t.Fatalf("expected 2 events ('o','k'), got %#v", evs)
		}
		if evs[0].(KeyEvent).Key != "o" || evs[1].(KeyEvent).Key != "k" {
			t.Fatalf("unexpected events: %#v", evs)
		}
	})
}

func TestInputTextBuffer(t *testing.T) {
	b := NewTextBuffer()
	b.InsertText("hello world")
	b.InsertNewline()
	b.InsertText("second line")

	if got := b.Text(); got != "hello world\nsecond line" {
		t.Fatalf("unexpected text: %q", got)
	}
	if row, col := b.CursorLocation(); row != 1 || col != 11 {
		t.Fatalf("unexpected cursor location: (%d,%d)", row, col)
	}

	b.MoveUp()
	if row, col := b.CursorLocation(); row != 0 || col != 11 {
		t.Fatalf("after MoveUp: (%d,%d)", row, col)
	}

	b.Home()
	b.MoveRight()
	b.KillToEnd()
	if got := b.Text(); got != "h\nsecond line" {
		t.Fatalf("after KillToEnd: %q", got)
	}

	b.MoveDown()
	b.End()
	b.DeleteWordBack()
	if got := b.Text(); got != "h\nsecond " {
		t.Fatalf("after DeleteWordBack: %q", got)
	}

	b.KillToStart()
	if got := b.Text(); got != "h\n" {
		t.Fatalf("after KillToStart: %q", got)
	}

	b.Backspace() // join lines
	if got := b.Text(); got != "h" {
		t.Fatalf("after Backspace join: %q", got)
	}

	b.Undo()
	if got := b.Text(); got != "h\n" {
		t.Fatalf("after Undo: %q", got)
	}

	// Soft-wrap VisualLines check
	b.SetText("abcdef\ngh")
	b.MoveLeft() // before 'h'
	lines, cRow, cCol := b.VisualLines(4)
	if len(lines) != 3 || lines[0] != "abcd" || lines[1] != "ef" || lines[2] != "gh" {
		t.Fatalf("unexpected VisualLines: %#v", lines)
	}
	if cRow != 2 || cCol != 1 {
		t.Fatalf("unexpected visual cursor: (%d,%d), want (2,1)", cRow, cCol)
	}

	b.Clear()
	if b.Text() != "" || b.Cursor() != 0 {
		t.Fatalf("expected empty buffer after Clear, got %q cursor=%d", b.Text(), b.Cursor())
	}
}

func TestInputHistoryNavigator(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "history")

	// Seed with prompt_toolkit-compatible format (including a multi-line entry).
	seed := "\n# 2026-01-01 10:00:00.000000\n+first\n\n# 2026-01-01 10:01:00.000000\n+line a\n+line b\n"
	if err := os.WriteFile(path, []byte(seed), 0o644); err != nil {
		t.Fatal(err)
	}

	h := NewHistoryNavigator(path)
	if v, ok := h.Prev("my draft"); !ok || v != "line a\nline b" {
		t.Fatalf("first Prev: got (%q, %v), want (%q, true)", v, ok, "line a\nline b")
	}
	if !h.Active() {
		t.Fatal("expected Active() to be true")
	}
	if v, ok := h.Prev("ignored"); !ok || v != "first" {
		t.Fatalf("second Prev: got (%q, %v), want (%q, true)", v, ok, "first")
	}
	if _, ok := h.Prev("ignored"); ok {
		t.Fatal("expected third Prev at oldest entry to return ok=false")
	}
	if v, ok := h.Next(); !ok || v != "line a\nline b" {
		t.Fatalf("first Next: got (%q, %v)", v, ok)
	}
	if v, ok := h.Next(); !ok || v != "my draft" {
		t.Fatalf("second Next should restore draft: got (%q, %v)", v, ok)
	}
	if h.Active() {
		t.Fatal("expected Active() to be false after returning to draft")
	}

	if err := h.Append("brand new"); err != nil {
		t.Fatal(err)
	}
	// Reload from disk with a new navigator to verify persistence.
	h2 := NewHistoryNavigator(path)
	entries := h2.Entries()
	if len(entries) != 3 || entries[0] != "brand new" || entries[1] != "line a\nline b" || entries[2] != "first" {
		t.Fatalf("unexpected reloaded entries: %#v", entries)
	}
}

func TestInputCompletionEngine(t *testing.T) {
	dir := t.TempDir()
	// Create normal files and ignored dirs.
	mustWrite := func(rel string) {
		p := filepath.Join(dir, rel)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	mustWrite("src/main.go")
	mustWrite("src/modal.go")
	mustWrite("README.md")
	mustWrite(".git/HEAD")
	mustWrite("node_modules/pkg/index.js")
	mustWrite(".venv/bin/python")
	mustWrite("__pycache__/mod.pyc")

	eng := NewCompletionEngineWithHome(t.TempDir(), dir, nil)

	// Slash command completions.
	if !IsCompletionTrigger("/mo") {
		t.Fatal("expected /mo to trigger completion")
	}
	cmds := eng.Complete("/mo")
	if len(cmds) != 1 || cmds[0].Value != "/model" || cmds[0].Meta == "" {
		t.Fatalf("unexpected slash completions for /mo: %#v", cmds)
	}
	allCmds := eng.Complete("/")
	if len(allCmds) < 10 {
		t.Fatalf("expected >=10 default slash commands, got %d", len(allCmds))
	}

	// @file completions skipping ignored dirs.
	files := eng.Complete("inspect @")
	if len(files) != 3 {
		t.Fatalf("expected 3 non-ignored files, got %d: %#v", len(files), files)
	}
	fuzzy := eng.Complete("open @mdl")
	if len(fuzzy) == 0 || fuzzy[0].Value != "@src/modal.go" {
		t.Fatalf("expected @src/modal.go first for @mdl, got %#v", fuzzy)
	}

	// Cap at 200 files.
	bigDir := t.TempDir()
	for i := 0; i < 230; i++ {
		p := filepath.Join(bigDir, fmt.Sprintf("file_%03d.txt", i))
		if err := os.WriteFile(p, []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	bigEng := NewCompletionEngine(bigDir, nil)
	if got := len(bigEng.Complete("@")); got != 200 {
		t.Fatalf("expected file cap of 200, got %d", got)
	}

	// Popup navigation & accept.
	pop := NewCompletionPopup()
	pop.Update("/", allCmds)
	if !pop.Visible() {
		t.Fatal("expected popup to be visible")
	}
	pop.MoveDown()
	if sel := pop.Selected(); sel == nil || sel.Value != allCmds[0].Value {
		t.Fatalf("unexpected selection after first MoveDown: %#v", sel)
	}
	pop.MoveDown()
	if sel := pop.Selected(); sel == nil || sel.Value != allCmds[1].Value {
		t.Fatalf("unexpected selection after second MoveDown: %#v", sel)
	}
	pop.MoveUp()
	if acc := pop.Accept(); acc == nil || acc.Value != allCmds[0].Value {
		t.Fatalf("unexpected accepted item: %#v", acc)
	}
	pop.Suppress()
	if pop.Visible() || !pop.IsSuppressed() {
		t.Fatalf("expected popup closed and suppressed")
	}
}

func TestInputCompletionEngineSkills(t *testing.T) {
	home := t.TempDir()
	cwd := t.TempDir()

	writeSkill := func(root, name, desc string) {
		p := filepath.Join(root, ".agents", "skills", name, "SKILL.md")
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		content := fmt.Sprintf("---\nname: %s\ndescription: %s\n---\n# %s\n", name, desc, name)
		if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}

	writeSkill(home, "fallacy-audit", "Audit arguments for logical fallacies")
	writeSkill(cwd, "local-helper", "Project helper skill")
	// Skill name matching built-in /model should not shadow built-in command.
	writeSkill(cwd, "model", "Should not override builtin")

	eng := NewCompletionEngineWithHome(home, cwd, nil)

	got := eng.Complete("/fall")
	if len(got) != 1 || got[0].Value != "/fallacy-audit" || got[0].Meta != "[skill] Audit arguments for logical fallacies" {
		t.Fatalf("unexpected skill completion for /fall: %#v", got)
	}

	gotLocal := eng.Complete("/local")
	if len(gotLocal) != 1 || gotLocal[0].Value != "/local-helper" || gotLocal[0].Meta != "[skill] Project helper skill" {
		t.Fatalf("unexpected local skill completion for /local: %#v", gotLocal)
	}

	gotModel := eng.Complete("/model")
	if len(gotModel) != 1 || strings.HasPrefix(gotModel[0].Meta, "[skill]") {
		t.Fatalf("expected built-in /model to take precedence over skill: %#v", gotModel)
	}
}

func TestInputPickerModal(t *testing.T) {
	opts := []PickerOption{
		{ID: "claude", Label: "Claude Sonnet", Detail: "default"},
		{ID: "gpt", Label: "GPT-5", Detail: "openai"},
		{ID: "gemini", Label: "Gemini Pro", Detail: "google"},
	}

	m := NewPickerModal("Model", opts, "gpt")
	if act := m.Active(); act == nil || act.ID != "gpt" {
		t.Fatalf("expected initial active 'gpt', got %#v", act)
	}

	// Type to filter to Gemini.
	for _, r := range "gem" {
		m.HandleEvent(KeyEvent{Key: string(r), Rune: r})
	}
	if len(m.Matches()) != 1 || m.Matches()[0].ID != "gemini" {
		t.Fatalf("expected only gemini after filter 'gem', got %#v", m.Matches())
	}

	lines := m.Render(60)
	joined := strings.Join(lines, "\n")
	if !strings.Contains(joined, "Model") || !strings.Contains(joined, "Gemini Pro") {
		t.Fatalf("rendered modal missing expected text:\n%s", joined)
	}

	// Confirm with Enter.
	m.HandleEvent(KeyEvent{Key: "enter"})
	if !m.Done() || m.Cancelled() {
		t.Fatalf("expected done & not cancelled")
	}
	if sel := m.Selected(); sel == nil || sel.ID != "gemini" {
		t.Fatalf("expected selected 'gemini', got %#v", sel)
	}

	// Cancel with Esc.
	m2 := NewPickerModal("Theme", opts, "")
	m2.HandleEvent(KeyEvent{Key: "down"})
	if act := m2.Active(); act == nil || act.ID != "gpt" {
		t.Fatalf("expected active 'gpt' after down, got %#v", act)
	}
	m2.HandleEvent(KeyEvent{Key: "escape"})
	if !m2.Done() || !m2.Cancelled() || m2.Selected() != nil {
		t.Fatalf("expected cancelled modal with nil selection")
	}

	// Custom value submission.
	m3 := NewPickerModal("Model", opts, "")
	m3.SetAllowCustom(true)
	for _, r := range "custom-1" {
		m3.HandleEvent(KeyEvent{Key: string(r), Rune: r})
	}
	m3.HandleEvent(KeyEvent{Key: "enter"})
	if sel := m3.Selected(); sel == nil || sel.ID != "custom-1" {
		t.Fatalf("expected custom selection 'custom-1', got %#v", sel)
	}
}
