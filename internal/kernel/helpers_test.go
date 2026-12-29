package kernel

import (
	"context"
	"encoding/base64"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestEnsureHelpersDirMaterializesEmbeddedPackage(t *testing.T) {
	dir, err := EnsureHelpersDir()
	if err != nil {
		t.Fatalf("EnsureHelpersDir: %v", err)
	}
	if !strings.Contains(filepath.Base(dir), "helpers-") {
		t.Fatalf("expected helpers-<hash> dir name, got %q", dir)
	}

	required := []string{
		filepath.Join(dir, "quartz", "__init__.py"),
		filepath.Join(dir, "quartz", "kernel", "__init__.py"),
		filepath.Join(dir, "quartz", "kernel", "helpers", "__init__.py"),
		filepath.Join(dir, "quartz", "kernel", "helpers", "_shared.py"),
		filepath.Join(dir, "quartz", "kernel", "helpers", "scratch.py"),
		filepath.Join(dir, "quartz", "kernel", "helpers", "fs.py"),
		filepath.Join(dir, "quartz", "kernel", "helpers", "media.py"),
		filepath.Join(dir, "quartz", "kernel", "helpers", "loader.py"),
	}
	for _, p := range required {
		if _, err := os.Stat(p); err != nil {
			t.Fatalf("expected materialized file %s: %v", p, err)
		}
	}

	// Second call returns the exact same cached directory.
	dir2, err := EnsureHelpersDir()
	if err != nil {
		t.Fatalf("EnsureHelpersDir 2: %v", err)
	}
	if dir2 != dir {
		t.Fatalf("expected stable helpers dir, got %q vs %q", dir2, dir)
	}
}

func TestExecCellHelpersAndBridging(t *testing.T) {
	workDir := t.TempDir()
	scratchDir := t.TempDir()

	// Create a sample text file for view() and attach().
	txtPath := filepath.Join(workDir, "sample.txt")
	if err := os.WriteFile(txtPath, []byte("line one\nline two\nline three\n"), 0o644); err != nil {
		t.Fatalf("write sample.txt: %v", err)
	}

	// Minimal valid 1x1 PNG.
	pngBytes, err := base64.StdEncoding.DecodeString(
		"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
	)
	if err != nil {
		t.Fatalf("decode png fixture: %v", err)
	}
	pngPath := filepath.Join(workDir, "dot.png")
	if err := os.WriteFile(pngPath, pngBytes, 0o644); err != nil {
		t.Fatalf("write dot.png: %v", err)
	}

	runner := NewRunner(RunnerConfig{
		CWD:        workDir,
		ScratchDir: scratchDir,
		SessionID:  "sess-helpers",
	})

	res, err := runner.ExecCell(context.Background(), `
s = scratch()
print("SCRATCH=" + str(s))
print("VIEW_START")
print(view(`+`"`+txtPath+`"`+`))
print("VIEW_END")
print("ATTACH_MSG=" + attach(`+`"`+txtPath+`"`+`))
print("IMAGE_MSG=" + view_image(`+`"`+pngPath+`"`+`))
`, ExecOptions{Timeout: 10 * time.Second})
	if err != nil {
		t.Fatalf("ExecCell: %v", err)
	}
	if !res.OK {
		t.Fatalf("expected OK, got exit=%d stderr=%q stdout=%q", res.ExitCode, res.Stderr, res.Stdout)
	}
	if !strings.Contains(res.Stdout, "SCRATCH="+scratchDir) {
		t.Fatalf("expected scratch() to return %q, stdout=%q", scratchDir, res.Stdout)
	}
	if !strings.Contains(res.Stdout, "1: line one") || !strings.Contains(res.Stdout, "2: line two") {
		t.Fatalf("expected view() to read sample.txt with line numbers, stdout=%q", res.Stdout)
	}

	if len(res.Attachments) != 1 || res.Attachments[0] != txtPath {
		t.Fatalf("expected Attachments=[%q], got %#v", txtPath, res.Attachments)
	}
	if len(res.Images) != 1 {
		t.Fatalf("expected 1 image, got %#v", res.Images)
	}
	img := res.Images[0]
	if img.MimeType != "image/png" {
		t.Fatalf("expected image/png, got %q", img.MimeType)
	}
	if img.Label != "dot.png" {
		t.Fatalf("expected label dot.png, got %q", img.Label)
	}
	decoded, err := base64.StdEncoding.DecodeString(img.DataBase64)
	if err != nil {
		t.Fatalf("decode returned image base64: %v", err)
	}
	if string(decoded) != string(pngBytes) {
		t.Fatalf("returned image bytes mismatch: got %d bytes, want %d bytes", len(decoded), len(pngBytes))
	}
}

func TestExecCellPreservesTracebackLineNumbers(t *testing.T) {
	runner := NewRunner(RunnerConfig{CWD: t.TempDir()})
	res, err := runner.ExecCell(context.Background(), "a = 1\nb = 2\nraise RuntimeError('boom')\n", ExecOptions{
		Timeout: 10 * time.Second,
	})
	if err != nil {
		t.Fatalf("ExecCell: %v", err)
	}
	if res.OK {
		t.Fatalf("expected failure, got OK")
	}
	if !strings.Contains(res.Stderr, `File "<cell>", line 3`) {
		t.Fatalf("expected exact traceback line 3, got %q", res.Stderr)
	}
}
