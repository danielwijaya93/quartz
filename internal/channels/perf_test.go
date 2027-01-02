package channels

import (
	"context"
	"strings"
	"testing"
	"time"
)

type nopProgressSink struct{}

func (nopProgressSink) UpsertProgress(_ context.Context, _ ProgressDraftPayload) error {
	return nil
}

func BenchmarkDetectSudoApprovalLargeOutput(b *testing.B) {
	largeNonSudo := strings.Repeat("stdout log line 0123456789abcdef\n", 40000) // ~1.3 MiB
	b.ReportAllocs()
	b.ResetTimer()
	for b.Loop() {
		id, _ := DetectSudoApproval(largeNonSudo)
		if id != "" {
			b.Fatal("unexpected match")
		}
	}
}

func BenchmarkDetectSudoApprovalLargeJSON(b *testing.B) {
	largeJSON := `{"status":"ok","stdout":"` + strings.Repeat("x", 1024*1024) + `"}`
	b.ReportAllocs()
	b.ResetTimer()
	for b.Loop() {
		id, _ := DetectSudoApproval(largeJSON)
		if id != "" {
			b.Fatal("unexpected match")
		}
	}
}

func BenchmarkProgressHandleACPUpdateLargeMap(b *testing.B) {
	tracker := NewProgressTracker(context.Background(), nopProgressSink{}, ProgressTrackerConfig{
		RFCMessageID:  "<bench@example.com>",
		FlushInterval: time.Hour,
	})
	defer tracker.Close()

	bigStr := strings.Repeat("output line 0123456789abcdef\n", 40000) // ~1.1 MiB
	update := map[string]any{
		"sessionUpdate": "tool_call_update",
		"toolCallId":    "tc-bench",
		"title":         "Run command",
		"kind":          "execute",
		"status":        "in_progress",
		"rawInput": map[string]any{
			"command": "echo hello",
		},
		"rawOutput": map[string]any{
			"ok":     true,
			"stdout": bigStr,
		},
	}

	b.ReportAllocs()
	b.ResetTimer()
	for b.Loop() {
		tracker.HandleACPUpdate(update)
	}
}
