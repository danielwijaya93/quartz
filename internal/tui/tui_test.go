package tui

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/danielwijaya93/quartz/internal/core"
)

func TestRunNonTTYSessionAndSlashDispatch(t *testing.T) {
	in := strings.NewReader("hello world\n/status\n/unknown\n/exit\nextra ignored\n")
	var out, errBuf bytes.Buffer

	var turns []string
	var slashes []string

	err := Run(context.Background(), AppConfig{
		PromptLabel: "quartz",
		ModelLabel:  func() string { return "claude-test" },
		SessionID:   func() string { return "sess-123" },
		In:          in,
		Out:         &out,
		Err:         &errBuf,
		HandleSlash: func(line string) (bool, string, bool) {
			slashes = append(slashes, line)
			switch line {
			case "/status":
				return true, "ok: active", false
			case "/exit":
				return true, "bye", true
			default:
				return false, "", false
			}
		},
		RunTurn: func(ctx context.Context, input string, obs *core.TurnObserver) (string, error) {
			turns = append(turns, input)
			if obs != nil && obs.OnTextDelta != nil {
				obs.OnTextDelta("echo: " + input)
			}
			return "echo: " + input, nil
		},
	})
	if err != nil {
		t.Fatalf("Run returned unexpected error: %v", err)
	}

	gotOut := out.String()
	for _, want := range []string{
		"quartz v2 (Go)",
		"model: claude-test",
		"session: sess-123",
		"/help",
		"echo: hello world",
		"ok: active",
		"echo: /unknown",
		"bye",
	} {
		if !strings.Contains(gotOut, want) {
			t.Errorf("output missing %q\nfull output:\n%s", want, gotOut)
		}
	}

	if len(turns) != 2 || turns[0] != "hello world" || turns[1] != "/unknown" {
		t.Fatalf("unexpected turns: %#v", turns)
	}
	if len(slashes) != 3 || slashes[0] != "/status" || slashes[1] != "/unknown" || slashes[2] != "/exit" {
		t.Fatalf("unexpected slashes: %#v", slashes)
	}
	if errBuf.Len() != 0 {
		t.Fatalf("unexpected stderr: %s", errBuf.String())
	}
}

func TestRunNonTTYMultilineAndEOF(t *testing.T) {
	in := strings.NewReader("line1 \\\nline2\n")
	var out, errBuf bytes.Buffer
	var gotInput string

	err := Run(context.Background(), AppConfig{
		In:  in,
		Out: &out,
		Err: &errBuf,
		RunTurn: func(ctx context.Context, input string, obs *core.TurnObserver) (string, error) {
			gotInput = input
			return "done", nil
		},
	})
	if err != nil {
		t.Fatalf("Run error: %v", err)
	}
	if gotInput != "line1 \nline2" {
		t.Fatalf("got input %q, want %q", gotInput, "line1 \nline2")
	}
	if !strings.Contains(out.String(), "done") {
		t.Fatalf("expected fallback final text 'done' in output:\n%s", out.String())
	}
}

func TestTurnRendererStreamingObserver(t *testing.T) {
	var buf bytes.Buffer
	r := NewTurnRenderer(&buf, true, false)
	obs := r.Observer()

	obs.OnThinkingDelta("pondering")
	obs.OnToolCall("tc-1", "python: print(42)")
	obs.OnToolResult("tc-1", core.CellResult{OK: true, Stdout: "42\n"})
	obs.OnToolCall("tc-2", "bash: false")
	obs.OnToolResult("tc-2", core.CellResult{OK: false, Stderr: "exit status 1"})
	obs.OnCompaction(core.CompactionResult{
		Reason:                core.CompactionSummarized,
		EstimatedTokensBefore: 10000,
		EstimatedTokensAfter:  3200,
	})
	obs.OnTextDelta("# Result\nThe answer is **42** and `ok`.\n")
	r.Finish("ignored because deltas arrived")

	out := buf.String()
	for _, want := range []string{
		"thinking",
		"▸ python",
		"print(42)",
		"✓",
		"42",
		"▸ bash",
		"✗",
		"exit status 1",
		"compacted (10000 → 3200 tokens)",
		ansiBold + ansiBrightB + "# Result",
		ansiBold + "42" + ansiReset,
		ansiCyan + "ok" + ansiReset,
	} {
		if !strings.Contains(out, want) {
			t.Errorf("rendered output missing %q\nfull output:\n%q", want, out)
		}
	}
	if strings.Contains(out, "ignored because deltas arrived") {
		t.Errorf("should not duplicate finalText when streaming deltas arrived")
	}
}

func TestMarkdownFormatting(t *testing.T) {
	input := "## Heading\nHere is **bold** and `code`.\n```go\nfmt.Println(\"hi\")\n```\n"
	colored := FormatMarkdown(input, true)
	for _, want := range []string{
		ansiBold + ansiBrightB + "## Heading",
		ansiBold + "bold" + ansiReset,
		ansiCyan + "code" + ansiReset,
		ansiCyan + `fmt.Println("hi")` + ansiReset,
	} {
		if !strings.Contains(colored, want) {
			t.Errorf("colored markdown missing %q\ngot: %q", want, colored)
		}
	}

	plain := FormatMarkdown(input, false)
	if plain != input {
		t.Fatalf("plain mode modified input:\ngot:  %q\nwant: %q", plain, input)
	}

	// Streaming chunk-by-chunk must match full render.
	stream := NewMarkdownRenderer(true)
	var assembled strings.Builder
	for i := 0; i < len(input); i += 5 {
		end := i + 5
		if end > len(input) {
			end = len(input)
		}
		assembled.WriteString(stream.Write(input[i:end]))
	}
	assembled.WriteString(stream.Flush())
	if assembled.String() != colored {
		t.Fatalf("streamed markdown mismatch:\ngot:  %q\nwant: %q", assembled.String(), colored)
	}
}

func TestEditorCursorHistoryAndCompletion(t *testing.T) {
	ed := NewEditor(DefaultSlashCommands)

	// Insert and cursor edits.
	for _, r := range "hello world" {
		ed.HandleKey(KeyEvent{Kind: KeyRune, Rune: r})
	}
	ed.HandleKey(KeyEvent{Kind: KeyHome})
	if ed.Cursor() != 0 {
		t.Fatalf("Home cursor = %d, want 0", ed.Cursor())
	}
	ed.HandleKey(KeyEvent{Kind: KeyRight})
	ed.HandleKey(KeyEvent{Kind: KeyDelete})
	if ed.Text() != "hllo world" {
		t.Fatalf("after Delete got %q", ed.Text())
	}
	ed.HandleKey(KeyEvent{Kind: KeyEnd})
	ed.HandleKey(KeyEvent{Kind: KeyBackspace})
	if ed.Text() != "hllo worl" {
		t.Fatalf("after Backspace got %q", ed.Text())
	}
	ed.HandleKey(KeyEvent{Kind: KeyCtrlA})
	ed.HandleKey(KeyEvent{Kind: KeyCtrlK})
	if ed.Text() != "" {
		t.Fatalf("after Ctrl+A Ctrl+K got %q", ed.Text())
	}

	ed.SetText("first second")
	ed.HandleKey(KeyEvent{Kind: KeyCtrlU})
	if ed.Text() != "" {
		t.Fatalf("after Ctrl+U got %q", ed.Text())
	}

	// History navigation preserving draft.
	ed.SetText("cmd one")
	res := ed.HandleKey(KeyEvent{Kind: KeyEnter})
	if res.Action != ActionSubmit || res.Text != "cmd one" {
		t.Fatalf("unexpected submit: %+v", res)
	}
	ed.SetText("cmd two")
	ed.HandleKey(KeyEvent{Kind: KeyEnter})

	ed.SetText("draft")
	ed.HandleKey(KeyEvent{Kind: KeyUp})
	if ed.Text() != "cmd two" {
		t.Fatalf("Up #1 got %q, want 'cmd two'", ed.Text())
	}
	ed.HandleKey(KeyEvent{Kind: KeyUp})
	if ed.Text() != "cmd one" {
		t.Fatalf("Up #2 got %q, want 'cmd one'", ed.Text())
	}
	ed.HandleKey(KeyEvent{Kind: KeyDown})
	if ed.Text() != "cmd two" {
		t.Fatalf("Down #1 got %q, want 'cmd two'", ed.Text())
	}
	ed.HandleKey(KeyEvent{Kind: KeyDown})
	if ed.Text() != "draft" {
		t.Fatalf("Down #2 got %q, want 'draft'", ed.Text())
	}

	// Multi-line Shift+Enter and trailing backslash Enter.
	ed.Clear()
	ed.SetText("a")
	ed.HandleKey(KeyEvent{Kind: KeyShiftEnter})
	ed.HandleKey(KeyEvent{Kind: KeyRune, Rune: 'b'})
	if ed.Text() != "a\nb" {
		t.Fatalf("Shift+Enter got %q, want 'a\\nb'", ed.Text())
	}
	ed.Clear()
	ed.SetText(`foo\`)
	res = ed.HandleKey(KeyEvent{Kind: KeyEnter})
	if res.Action != ActionNone || ed.Text() != "foo\n" {
		t.Fatalf("backslash Enter got action=%v text=%q", res.Action, ed.Text())
	}

	// Tab completion.
	ed.Clear()
	ed.SetText("/co")
	cands := ed.CompleteSlash()
	if ed.Text() != "/compact" || len(cands) != 0 {
		t.Fatalf("unique completion got text=%q cands=%v", ed.Text(), cands)
	}

	ed.Clear()
	ed.SetText("/s")
	cands = ed.CompleteSlash()
	if ed.Text() != "/s" || len(cands) != 2 {
		t.Fatalf("ambiguous completion got text=%q cands=%v", ed.Text(), cands)
	}

	ed.Clear()
	ed.SetText("hello /s")
	cands = ed.CompleteSlash()
	if len(cands) != 0 {
		t.Fatalf("non-leading slash should not complete, got %v", cands)
	}

	// Ctrl+C clears line, Ctrl+D exits only when empty.
	ed.SetText("x")
	if got := ed.HandleKey(KeyEvent{Kind: KeyCtrlC}); got.Action != ActionCancel || ed.Text() != "" {
		t.Fatalf("Ctrl+C got %+v text=%q", got, ed.Text())
	}
	if got := ed.HandleKey(KeyEvent{Kind: KeyCtrlD}); got.Action != ActionExit {
		t.Fatalf("Ctrl+D on empty got %+v, want ActionExit", got)
	}
}

func TestReadKeyDecoder(t *testing.T) {
	raw := "\x1b[A\x1b[B\x1b[C\x1b[D\x1b[H\x1b[F\x1b[3~\x1b[13;2u\x01\x03\x04\x05\x0b\x15\x1b[200~hi\nbye\x1b[201~é"
	br := bufio.NewReader(strings.NewReader(raw))

	want := []KeyEvent{
		{Kind: KeyUp},
		{Kind: KeyDown},
		{Kind: KeyRight},
		{Kind: KeyLeft},
		{Kind: KeyHome},
		{Kind: KeyEnd},
		{Kind: KeyDelete},
		{Kind: KeyShiftEnter},
		{Kind: KeyCtrlA},
		{Kind: KeyCtrlC},
		{Kind: KeyCtrlD},
		{Kind: KeyCtrlE},
		{Kind: KeyCtrlK},
		{Kind: KeyCtrlU},
		{Kind: KeyPaste, Text: "hi\nbye"},
		{Kind: KeyRune, Rune: 'é'},
	}
	for i, w := range want {
		got, err := readKey(br)
		if err != nil {
			t.Fatalf("key %d error: %v", i, err)
		}
		if got != w {
			t.Fatalf("key %d: got %+v, want %+v", i, got, w)
		}
	}
}

func TestRunTTYSubmissionCtrlCCancelsTurn(t *testing.T) {
	keyCh := make(chan inputMsg, 2)
	sigCh := make(chan os.Signal, 1)
	var out, errBuf bytes.Buffer

	started := make(chan struct{})
	cfg := AppConfig{
		Out: &out,
		Err: &errBuf,
		RunTurn: func(ctx context.Context, input string, obs *core.TurnObserver) (string, error) {
			close(started)
			<-ctx.Done()
			return "", ctx.Err()
		},
	}

	done := make(chan bool, 1)
	go func() {
		done <- runTTYSubmission(context.Background(), cfg, "long task", keyCh, sigCh, func() {}, false, false)
	}()

	<-started
	keyCh <- inputMsg{ev: KeyEvent{Kind: KeyCtrlC}}

	select {
	case shouldExit := <-done:
		if shouldExit {
			t.Fatalf("Ctrl+C during active turn should NOT exit the TUI")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for turn cancellation")
	}

	if !strings.Contains(errBuf.String(), "[turn cancelled]") {
		t.Fatalf("expected cancellation notice in stderr, got %q", errBuf.String())
	}
	if errors.Is(context.Background().Err(), context.Canceled) {
		t.Fatal("parent context must remain live")
	}
}
