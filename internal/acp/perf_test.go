package acp

import (
	"bytes"
	"strings"
	"testing"
)

func BenchmarkClientAppendStderr(b *testing.B) {
	c := NewClient(nil)
	chunk := bytes.Repeat([]byte("stderr log line with diagnostic context\n"), 200) // ~8 KiB
	// Prime past maxStderrTailBytes so we measure steady-state rolling writes.
	for range 12 {
		c.appendStderr(chunk)
	}
	b.ReportAllocs()
	b.ResetTimer()
	for b.Loop() {
		c.appendStderr(chunk)
	}
}

func BenchmarkSummaryTextLargePayload(b *testing.B) {
	bigText := strings.Repeat("line of verbose tool output with some data 0123456789\n", 20000) // ~1.1 MiB
	items := make([]any, 500)
	for i := range items {
		items[i] = map[string]any{
			"id":      i,
			"message": "entry payload with extra text",
			"blob":    bigText[:1024],
		}
	}
	update := map[string]any{
		"sessionUpdate": "tool_call_update",
		"toolCallId":    "tc-1",
		"rawOutput": map[string]any{
			"status": "ok",
			"stdout": bigText,
			"items":  items,
		},
	}
	b.ReportAllocs()
	b.ResetTimer()
	for b.Loop() {
		if s := summaryText(update); len(s) == 0 {
			b.Fatal("empty summary")
		}
	}
}
