package jmap

import (
	"slices"
	"strings"
	"testing"
	"unicode/utf8"
)

func TestExtractEmailAddress(t *testing.T) {
	tests := []struct {
		name string
		raw  string
		want string
	}{
		{"empty", "", ""},
		{"whitespace only", "   \t\n ", ""},
		{"bare lowercase", "alice@example.com", "alice@example.com"},
		{"bare uppercase", "  Alice@Example.COM  ", "alice@example.com"},
		{"display name", `"Alice Smith" <Alice@Example.COM>`, "alice@example.com"},
		{"angle brackets", "<Bob@Test.Org>", "bob@test.org"},
		{"malformed fallback", "Not An Email", "not an email"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := ExtractEmailAddress(tc.raw); got != tc.want {
				t.Fatalf("ExtractEmailAddress(%q) = %q, want %q", tc.raw, got, tc.want)
			}
		})
	}
}

func TestFormatSanitizeFilename(t *testing.T) {
	longASCII := strings.Repeat("a", 300) + ".pdf"
	longUTF8 := strings.Repeat("é", 200) + ".txt" // 400 bytes + 4 bytes

	tests := []struct {
		name  string
		input string
		want  string
	}{
		{"simple", "report.pdf", "report.pdf"},
		{"unix path traversal", "../../etc/passwd", "passwd"},
		{"windows backslash path", `C:\Users\alice\notes.txt`, "notes.txt"},
		{"control chars", "bad\x00name\r\n.txt", "badname.txt"},
		{"empty", "", "attachment"},
		{"whitespace", "   ", "attachment"},
		{"single dot", ".", "attachment"},
		{"double dot", "..", "attachment"},
		{"trailing slash", "dir/", "attachment"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := SanitizeFilename(tc.input); got != tc.want {
				t.Fatalf("SanitizeFilename(%q) = %q, want %q", tc.input, got, tc.want)
			}
		})
	}

	gotASCII := SanitizeFilename(longASCII)
	if len(gotASCII) != maxFilenameBytes || !strings.HasSuffix(gotASCII, ".pdf") {
		t.Fatalf("long ASCII sanitize: len=%d val=%q", len(gotASCII), gotASCII)
	}

	gotUTF8 := SanitizeFilename(longUTF8)
	if len(gotUTF8) > maxFilenameBytes || !utf8.ValidString(gotUTF8) || !strings.HasSuffix(gotUTF8, ".txt") {
		t.Fatalf("long UTF-8 sanitize: len=%d valid=%v val=%q", len(gotUTF8), utf8.ValidString(gotUTF8), gotUTF8)
	}
}

func TestTruncateUTF8Filename(t *testing.T) {
	tests := []struct {
		name     string
		input    string
		maxBytes int
		want     string
	}{
		{"under limit", "short.txt", 255, "short.txt"},
		{"exact limit", "12345.txt", 9, "12345.txt"},
		{"preserves ext", "abcdefghij.pdf", 10, "abcdef.pdf"},
		{"no ext", "abcdefghij", 5, "abcde"},
		{"utf8 boundary", "ééé.txt", 8, "éé.txt"},
		{"dot stem fallback", "..aaaa.txt", 6, "attachment"},
		{"dot stem fallback fits", ".." + strings.Repeat(" ", 10) + "a.t", 12, "attachment.t"},
		{"huge ext ignored", "a." + strings.Repeat("x", 20), 10, "a." + strings.Repeat("x", 8)},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got := truncateUTF8Filename(tc.input, tc.maxBytes)
			if got != tc.want {
				t.Fatalf("truncateUTF8Filename(%q, %d) = %q, want %q", tc.input, tc.maxBytes, got, tc.want)
			}
			if !utf8.ValidString(got) {
				t.Fatalf("invalid utf-8 result: %q", got)
			}
		})
	}
}

func TestStripHTML(t *testing.T) {
	tests := []struct {
		name string
		raw  string
		want string
	}{
		{"plain text", "Hello world", "Hello world"},
		{"paragraphs and br", "<p>Line 1</p><p>Line 2<br/>Line 3</p>", "Line 1\n\nLine 2\nLine 3"},
		{"drops script and style", "<div>Hi<script>alert(1)</script><style>body{color:red}</style> there</div>", "Hi there"},
		{"self closing script", "<script/>Visible", "Visible"},
		{"html comments", "Before<!-- hidden comment -->After", "BeforeAfter"},
		{"unclosed comment", "Before<!-- never closed", "Before"},
		{"unclosed tag", "Before <span", "Before <span"},
		{"entities", "A &amp; B &lt; C &#39;ok&#39;", "A & B < C 'ok'"},
		{"doctype and processing instruction", "<!DOCTYPE html><?xml version='1.0'?><p>Body</p>", "Body"},
		{"collapses blank lines", "<p>A</p><br><br><br><p>B</p>", "A\n\nB"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := StripHTML(tc.raw); got != tc.want {
				t.Fatalf("StripHTML(%q) = %q, want %q", tc.raw, got, tc.want)
			}
		})
	}
}

func TestReplyHelpers(t *testing.T) {
	t.Run("isOutlookSeparator", func(t *testing.T) {
		lines := []string{
			"Hello",
			"____________________________",
			"",
			"From: Alice <alice@example.com>",
			"Sent: Monday",
		}
		if !isOutlookSeparator(lines, 1) {
			t.Fatal("expected outlook separator with From:")
		}

		twoHeaders := []string{
			"____________________________",
			"Date: Mon",
			"Subject: Hi",
		}
		if !isOutlookSeparator(twoHeaders, 0) {
			t.Fatal("expected outlook separator with >=2 headers")
		}

		notSep := []string{
			"____________________________",
			"Just a regular line",
		}
		if isOutlookSeparator(notSep, 0) {
			t.Fatal("expected non-separator")
		}
		if isOutlookSeparator([]string{"____________________________"}, 0) {
			t.Fatal("expected false at end of slice")
		}
	})

	t.Run("findReplySeparatorIndex", func(t *testing.T) {
		fenced := []string{
			"```",
			"-----Original Message-----",
			"```",
			"Real text",
			"-----Original Message-----",
			"Old text",
		}
		if got := findReplySeparatorIndex(fenced); got != 4 {
			t.Fatalf("got %d, want 4", got)
		}

		outlook := []string{
			"Reply",
			"_______________",
			"From: bob@example.com",
		}
		if got := findReplySeparatorIndex(outlook); got != 1 {
			t.Fatalf("got %d, want 1", got)
		}

		none := []string{"Line 1", "Line 2"}
		if got := findReplySeparatorIndex(none); got != 2 {
			t.Fatalf("got %d, want 2", got)
		}
	})

	t.Run("stripTrailingSignature", func(t *testing.T) {
		withDash := []string{"Body", "-- ", "Alice", "Engineer", ""}
		if got := stripTrailingSignature(withDash); !slices.Equal(got, []string{"Body"}) {
			t.Fatalf("dash sig: got %q", got)
		}

		withMobile := []string{"Body", "Sent from my iPhone"}
		if got := stripTrailingSignature(withMobile); !slices.Equal(got, []string{"Body"}) {
			t.Fatalf("mobile sig: got %q", got)
		}

		noSig := []string{"Line 1", "Line 2"}
		if got := stripTrailingSignature(noSig); !slices.Equal(got, []string{"Line 1", "Line 2"}) {
			t.Fatalf("no sig: got %q", got)
		}

		if got := stripTrailingSignature([]string{"  ", ""}); got != nil {
			t.Fatalf("blank only: got %q, want nil", got)
		}
	})

	t.Run("findAttributionStart", func(t *testing.T) {
		single := []string{"Reply", "", "On Mon, Jan 1, Alice wrote:", ""}
		idx, ok := findAttributionStart(single)
		if !ok || idx != 2 {
			t.Fatalf("single-line attribution: idx=%d ok=%v", idx, ok)
		}

		multi := []string{"Reply", "On Mon, Jan 1, 2026 at 10:00 AM", "Alice <alice@example.com>", "wrote:"}
		idx, ok = findAttributionStart(multi)
		if !ok || idx != 1 {
			t.Fatalf("multi-line attribution: idx=%d ok=%v", idx, ok)
		}

		if _, ok := findAttributionStart([]string{"Just a normal line"}); ok {
			t.Fatal("expected no attribution")
		}
	})

	t.Run("popTrailingQuoteLines", func(t *testing.T) {
		lines := []string{"Hello", "> quoted 1", "", "> quoted 2", ""}
		rem, saw := popTrailingQuoteLines(lines)
		if !saw || !slices.Equal(rem, []string{"Hello"}) {
			t.Fatalf("got rem=%q saw=%v", rem, saw)
		}

		noQuote := []string{"Hello", "World"}
		rem, saw = popTrailingQuoteLines(noQuote)
		if saw || !slices.Equal(rem, []string{"Hello", "World"}) {
			t.Fatalf("no quote: got rem=%q saw=%v", rem, saw)
		}
	})
}

func TestStripQuotedReplyVariants(t *testing.T) {
	tests := []struct {
		name string
		in   string
		want string
	}{
		{"empty", "   ", ""},
		{"gmail quote with mobile footer", "Sounds good!\n\nOn Tue, Alice wrote:\n> old\n\nSent from my iPhone", "Sounds good!"},
		{"outlook separator", "Got it.\r\n\r\n______________________\r\nFrom: bob@example.com\r\nOld body", "Got it."},
		{"all quoted falls back", "> only quoted text", "> only quoted text"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := StripQuotedReply(tc.in); got != tc.want {
				t.Fatalf("StripQuotedReply(%q) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}

func FuzzStripHTML(f *testing.F) {
	seeds := []string{
		"",
		"<p>Hello &amp; world</p>",
		"<script>var x = 1;</script><div>ok</div>",
		"<!-- unclosed comment",
		"<style><style>nested</style></style>text",
		"<div attr='>'>text<br/>next</div>",
	}
	for _, s := range seeds {
		f.Add(s)
	}
	f.Fuzz(func(_ *testing.T, raw string) {
		_ = StripHTML(raw)
	})
}

func FuzzSanitizeFilename(f *testing.F) {
	seeds := []string{
		"",
		".",
		"..",
		"../../etc/passwd",
		`C:\dir\file.txt`,
		"bad\x00\r\nname.pdf",
		strings.Repeat("é", 150) + ".tar.gz",
	}
	for _, s := range seeds {
		f.Add(s)
	}
	f.Fuzz(func(t *testing.T, raw string) {
		got := SanitizeFilename(raw)
		if got == "" || got == "." || got == ".." {
			t.Fatalf("unsafe sanitized filename %q for input %q", got, raw)
		}
		if len(got) > maxFilenameBytes {
			t.Fatalf("sanitized filename exceeds %d bytes: len=%d", maxFilenameBytes, len(got))
		}
		if strings.ContainsAny(got, `/\`) {
			t.Fatalf("sanitized filename contains path separator: %q", got)
		}
		if utf8.ValidString(raw) && !utf8.ValidString(got) {
			t.Fatalf("sanitized filename is not valid UTF-8 for valid UTF-8 input: %q", got)
		}
	})
}

func FuzzStripQuotedReply(f *testing.F) {
	seeds := []string{
		"",
		"Hello\n\nOn Mon, Alice wrote:\n> quote\n",
		"Reply\n----Original Message----\nOld",
		"Reply\n_________________\nFrom: a@b.com\nSent: today\n",
		"```\n----Original Message----\n```\nBody",
	}
	for _, s := range seeds {
		f.Add(s)
	}
	f.Fuzz(func(_ *testing.T, raw string) {
		_ = StripQuotedReply(raw)
	})
}
