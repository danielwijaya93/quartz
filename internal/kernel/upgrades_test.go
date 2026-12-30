package kernel

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
	"unicode/utf8"
)

func TestTailBufferUTF8Safe(t *testing.T) {
	tb := newTailBuffer(5)
	// "é" is 2 bytes (0xC3 0xA9); writing 4 of them = 8 bytes, truncates mid-rune.
	_, _ = tb.Write([]byte("éééé"))
	s, trunc := tb.StringAndTruncated()
	if !trunc {
		t.Fatal("expected truncated=true")
	}
	if !utf8.ValidString(s) {
		t.Fatalf("tailBuffer returned invalid UTF-8: %q", s)
	}
}

func TestResolveTempDirHonorsEnv(t *testing.T) {
	custom := t.TempDir()
	t.Setenv("TMPDIR", custom)
	if got := resolveTempDir(); got != custom {
		t.Fatalf("resolveTempDir = %q, want %q", got, custom)
	}
	prefix := t.TempDir()
	prefixTmp := filepath.Join(prefix, "tmp")
	if err := os.MkdirAll(prefixTmp, 0o755); err != nil {
		t.Fatalf("mkdir prefix/tmp: %v", err)
	}
	t.Setenv("TMPDIR", "")
	t.Setenv("PREFIX", prefix)
	if got := resolveTempDir(); got != prefixTmp {
		t.Fatalf("resolveTempDir PREFIX fallback = %q, want %q", got, prefixTmp)
	}
}

func TestHelpersReadySentinelAndStandalonePyCheck(t *testing.T) {
	dir, err := EnsureHelpersDir()
	if err != nil {
		t.Fatalf("EnsureHelpersDir: %v", err)
	}
	sentinel := filepath.Join(dir, ".ready")
	if _, err := os.Stat(sentinel); err != nil {
		t.Fatalf("expected .ready sentinel at %s: %v", sentinel, err)
	}

	// Verify write() on a .py file with syntax error warns via ast.parse instead of ModuleNotFoundError.
	workDir := t.TempDir()
	runner := NewRunner(RunnerConfig{CWD: workDir})
	res, err := runner.ExecCell(context.Background(), `
print(write("bad.py", "def broken(:\n    pass\n"))
`, ExecOptions{Timeout: 10 * time.Second})
	if err != nil {
		t.Fatalf("ExecCell: %v", err)
	}
	if !res.OK {
		t.Fatalf("expected OK (no ModuleNotFoundError), got stderr=%q stdout=%q", res.Stderr, res.Stdout)
	}
	if !strings.Contains(res.Stdout, "SyntaxError") {
		t.Fatalf("expected ast.parse SyntaxError warning, got stdout=%q", res.Stdout)
	}
}
