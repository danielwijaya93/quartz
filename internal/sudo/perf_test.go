package sudo

import (
	"bytes"
	"io"
	"sync"
	"testing"
)

type repeatReader struct {
	data      []byte
	remaining int
}

func (r *repeatReader) Read(p []byte) (int, error) {
	if r.remaining <= 0 {
		return 0, io.EOF
	}
	n := len(p)
	if n > r.remaining {
		n = r.remaining
	}
	if n > len(r.data) {
		n = len(r.data)
	}
	n = copy(p[:n], r.data)
	r.remaining -= n
	return n, nil
}

func BenchmarkDrainStreamTail(b *testing.B) {
	chunk := bytes.Repeat([]byte("command output line for tail ring benchmark\n"), 186) // ~8 KiB
	const totalBytes = 4 * 1024 * 1024                                                  // 4 MiB per op
	const maxTailBytes = 64 * 1024
	b.ReportAllocs()
	b.ResetTimer()
	for b.Loop() {
		r := &repeatReader{data: chunk, remaining: totalBytes}
		var out []byte
		var wg sync.WaitGroup
		wg.Add(1)
		drainStreamTail(r, maxTailBytes, &out, &wg)
		wg.Wait()
		if len(out) == 0 {
			b.Fatal("empty tail")
		}
	}
}

func TestDrainStreamTailRingCorrectness(t *testing.T) {
	cases := []struct {
		name      string
		input     string
		maxBytes  int
		wantTrunc bool
		wantTail  string
	}{
		{"empty", "", 8, false, ""},
		{"under_cap", "hello", 8, false, "hello"},
		{"exact_cap", "12345678", 8, false, "12345678"},
		{"over_cap_by_one", "123456789", 8, true, "23456789"},
		{"large_wrap", string(bytes.Repeat([]byte("abcdefghij"), 1000)) + "END!", 12, true, "cdefghijEND!"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var out []byte
			var wg sync.WaitGroup
			wg.Add(1)
			drainStreamTail(bytes.NewReader([]byte(tc.input)), tc.maxBytes, &out, &wg)
			wg.Wait()
			want := tc.wantTail
			if tc.wantTrunc {
				want = "[...output truncated...]\n" + tc.wantTail
			}
			if string(out) != want {
				t.Fatalf("got %q, want %q", string(out), want)
			}
		})
	}
}
