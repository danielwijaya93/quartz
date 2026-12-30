package tui

import (
	"bytes"
	"strings"
	"testing"
)

func TestClipCellsANSIAware(t *testing.T) {
	// Styled text clipped mid-way must preserve escape prefix, respect cell width, and append reset.
	in := "\x1b[1;31mhello world\x1b[0m"
	got := ClipCells(in, 5)
	want := "\x1b[1;31mhello\x1b[0m"
	if got != want {
		t.Fatalf("ClipCells CSI mismatch:\n got=%q\nwant=%q", got, want)
	}
	if CellWidth(got) != 5 {
		t.Fatalf("expected CellWidth 5, got %d", CellWidth(got))
	}

	// OSC 8 hyperlink sequences count as 0 cells.
	osc := "\x1b]8;;https://example.com\x07click here\x1b]8;;\x07"
	gotOSC := ClipCells(osc, 5)
	if StripANSI(gotOSC) != "click" {
		t.Fatalf("expected stripped 'click', got %q", StripANSI(gotOSC))
	}
	if !strings.HasSuffix(gotOSC, "\x1b[0m") {
		t.Fatalf("expected reset suffix after clipping OSC string, got %q", gotOSC)
	}

	// Unclipped ANSI string should be returned verbatim.
	if same := ClipCells(in, 20); same != in {
		t.Fatalf("expected unclipped string verbatim, got %q", same)
	}
}

func TestComposeDockFrameCursorInModal(t *testing.T) {
	pal := ANSIPalette
	modal := NewPickerModal("Pick", []PickerOption{{ID: "a", Label: "alpha"}}, "a")
	mLines, mRow, mCol := modal.RenderWithCursor(60)

	frame := ComposeDockFrame(DockFrameState{
		StatusLine:    StyleText(pal.Warning, "status"),
		ModalLines:    mLines,
		CursorInModal: true,
		CursorRow:     mRow,
		CursorCol:     mCol,
		InputLines:    []string{"draft"},
	}, 60, pal)

	// StatusLine occupies row 0, so modalTop = 1.
	wantRow := 1 + mRow
	if frame.CursorRow != wantRow || frame.CursorCol != mCol {
		t.Fatalf("expected cursor in modal (%d,%d), got (%d,%d) (editorTop=%d)",
			wantRow, mCol, frame.CursorRow, frame.CursorCol, frame.EditorTop)
	}
	// StatusLine must not be double-styled with pal.Muted.
	if strings.HasPrefix(frame.Lines[0], pal.Muted+pal.Warning) {
		t.Fatalf("StatusLine was double-styled: %q", frame.Lines[0])
	}
}

func TestWrapANSIPreservesIndentAndSGR(t *testing.T) {
	in := "    \x1b[32malpha beta gamma delta\x1b[0m"
	lines := wrapANSI(in, 16)
	if len(lines) < 2 {
		t.Fatalf("expected wrapped output, got %v", lines)
	}
	if !strings.HasPrefix(lines[0], "    ") || !strings.HasPrefix(lines[1], "    ") {
		t.Fatalf("expected leading indent preserved on all lines, got %q", lines)
	}
	if !strings.HasSuffix(lines[0], "\x1b[0m") {
		t.Fatalf("expected SGR reset at end of wrapped line 0, got %q", lines[0])
	}
	if !strings.HasPrefix(lines[1], "    \x1b[32m") {
		t.Fatalf("expected active SGR reopened on line 1, got %q", lines[1])
	}
}

func TestTailBufferAndTruncateRunes(t *testing.T) {
	tb := newTailBuffer(8)
	_, _ = tb.Write([]byte("0123456789abcdef"))
	if !tb.Truncated() || tb.String() != "89abcdef" {
		t.Fatalf("unexpected tailBuffer state: truncated=%v str=%q", tb.Truncated(), tb.String())
	}

	got := truncateRunes("こんにちは世界", 5)
	if got != "こん..." {
		t.Fatalf("expected rune-safe truncation 'こん...', got %q", got)
	}
}

func TestRendererWidthShrinkClears(t *testing.T) {
	var buf bytes.Buffer
	r := NewInlineRenderer(&buf)
	pal := ANSIPalette
	r.PaintDock(ComposeDockFrame(DockFrameState{InputLines: []string{"hello world"}}, 80, pal))
	buf.Reset()
	r.PaintDock(ComposeDockFrame(DockFrameState{InputLines: []string{"hello world"}}, 40, pal))
	if !strings.Contains(buf.String(), "\r\x1b[J") {
		t.Fatalf("expected width-shrink redraw to clear stale wrapped rows, got %q", buf.String())
	}
}
