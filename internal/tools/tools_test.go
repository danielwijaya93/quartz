package tools

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/danielwijaya93/quartz/internal/background"
	"github.com/danielwijaya93/quartz/internal/kernel"
)

func mustArgs(t *testing.T, v any) string {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("marshal args: %v", err)
	}
	return string(b)
}

func TestRegistryDefaultToolsAndReadOnlyFlags(t *testing.T) {
	reg := DefaultRegistry(Options{Cwd: t.TempDir()})
	wantTools := []string{
		"read", "edit", "write", "ls", "find", "rg",
		"bash", "update_todo", "attach_file", "view_image", "python",
	}
	for _, name := range wantTools {
		if !reg.Has(name) {
			t.Fatalf("missing default tool %q", name)
		}
	}
	for _, ro := range []string{"read", "ls", "find", "rg", "attach_file", "view_image"} {
		if !reg.IsReadOnly(ro) {
			t.Errorf("expected %q to be read-only", ro)
		}
	}
	for _, rw := range []string{"edit", "write", "bash", "update_todo", "python"} {
		if reg.IsReadOnly(rw) {
			t.Errorf("expected %q to be mutating (not read-only)", rw)
		}
	}
	if _, err := reg.Execute(context.Background(), "nonexistent", "{}"); err == nil {
		t.Fatal("expected error for unknown tool")
	}
}

func TestWriteReadEditTools(t *testing.T) {
	dir := t.TempDir()
	reg := DefaultRegistry(Options{Cwd: dir})
	ctx := context.Background()

	// Write creates parent directories atomically.
	res, err := reg.Execute(ctx, "write", mustArgs(t, map[string]any{
		"path":    "sub/hello.txt",
		"content": "alpha\nbeta\ngamma\ndelta\n",
	}))
	if err != nil || !res.OK {
		t.Fatalf("write failed: res=%+v err=%v", res, err)
	}

	// Read with line numbers and range.
	res, err = reg.Execute(ctx, "read", mustArgs(t, map[string]any{
		"path":  "sub/hello.txt",
		"start": 2,
		"end":   3,
	}))
	if err != nil || !res.OK {
		t.Fatalf("read failed: res=%+v err=%v", res, err)
	}
	if !strings.Contains(res.Stdout, "2: beta") || !strings.Contains(res.Stdout, "3: gamma") {
		t.Fatalf("unexpected read output: %q", res.Stdout)
	}

	// Read raw.
	res, err = reg.Execute(ctx, "read", mustArgs(t, map[string]any{
		"path":  "sub/hello.txt",
		"start": 2,
		"end":   2,
		"raw":   true,
	}))
	if err != nil || !res.OK || res.Stdout != "beta\n\n--- [2 more lines; continue with read(\"sub/hello.txt\", start=3, raw=true)] ---" {
		t.Fatalf("unexpected raw read output: %q (err=%v)", res.Stdout, err)
	}

	// Closest-sibling hint on missing file.
	res, err = reg.Execute(ctx, "read", mustArgs(t, map[string]any{"path": "sub/helo.txt"}))
	if err != nil || res.OK || !strings.Contains(res.Stderr, "hello.txt") {
		t.Fatalf("expected closest-sibling hint, got res=%+v err=%v", res, err)
	}

	// Multi-path read.
	_, _ = reg.Execute(ctx, "write", mustArgs(t, map[string]any{"path": "sub/two.txt", "content": "one\ntwo\n"}))
	res, err = reg.Execute(ctx, "read", mustArgs(t, map[string]any{"paths": []string{"sub/hello.txt", "sub/two.txt"}}))
	if err != nil || !res.OK || !strings.Contains(res.Stdout, "=== sub/hello.txt") || !strings.Contains(res.Stdout, "=== sub/two.txt") {
		t.Fatalf("unexpected multi-path read: res=%+v err=%v", res, err)
	}

	// Atomic multi-span edit with unified diff.
	res, err = reg.Execute(ctx, "edit", mustArgs(t, map[string]any{
		"path": "sub/hello.txt",
		"edits": []map[string]string{
			{"old": "alpha", "new": "ALPHA"},
			{"old": "delta", "new": "DELTA"},
		},
	}))
	if err != nil || !res.OK || !strings.Contains(res.Stdout, "-alpha") || !strings.Contains(res.Stdout, "+ALPHA") {
		t.Fatalf("unexpected edit output: res=%+v err=%v", res, err)
	}

	// Overlap rejection leaves file intact.
	res, err = reg.Execute(ctx, "edit", mustArgs(t, map[string]any{
		"path": "sub/hello.txt",
		"edits": []map[string]string{
			{"old": "ALPHA\nbeta", "new": "X"},
			{"old": "beta\ngamma", "new": "Y"},
		},
	}))
	if err != nil || res.OK || !strings.Contains(res.Stderr, "overlap") {
		t.Fatalf("expected overlap error, got res=%+v err=%v", res, err)
	}

	// Ambiguous match rejection.
	_, _ = reg.Execute(ctx, "write", mustArgs(t, map[string]any{"path": "dup.txt", "content": "dup\ndup\n"}))
	res, err = reg.Execute(ctx, "edit", mustArgs(t, map[string]any{
		"path":  "dup.txt",
		"edits": []map[string]string{{"old": "dup", "new": "one"}},
	}))
	if err != nil || res.OK || !strings.Contains(res.Stderr, "matched 2 times") {
		t.Fatalf("expected ambiguous match error, got res=%+v err=%v", res, err)
	}
}

func TestLsFindRGTools(t *testing.T) {
	dir := t.TempDir()
	_ = os.MkdirAll(filepath.Join(dir, "a_dir"), 0o755)
	_ = os.MkdirAll(filepath.Join(dir, ".git"), 0o755)
	_ = os.MkdirAll(filepath.Join(dir, "node_modules"), 0o755)
	_ = os.WriteFile(filepath.Join(dir, "z_file.go"), []byte("package main\n// needle_token here\n"), 0o644)
	_ = os.WriteFile(filepath.Join(dir, "a_dir", "inner.txt"), []byte("hello needle_token\n"), 0o644)
	_ = os.WriteFile(filepath.Join(dir, ".git", "config"), []byte("needle_token\n"), 0o644)
	_ = os.WriteFile(filepath.Join(dir, "node_modules", "pkg.js"), []byte("needle_token\n"), 0o644)

	reg := DefaultRegistry(Options{Cwd: dir})
	ctx := context.Background()

	// ls sorts dirs first with trailing '/'.
	res, err := reg.Execute(ctx, "ls", "{}")
	if err != nil || !res.OK {
		t.Fatalf("ls failed: res=%+v err=%v", res, err)
	}
	lines := strings.Split(res.Stdout, "\n")
	if len(lines) == 0 || lines[0] != ".git/" || !strings.Contains(res.Stdout, "a_dir/") {
		t.Fatalf("unexpected ls order: %v", lines)
	}
	if strings.Index(res.Stdout, "a_dir/") > strings.Index(res.Stdout, "z_file.go") {
		t.Fatalf("expected dirs before files: %q", res.Stdout)
	}

	// find skips .git and node_modules.
	res, err = reg.Execute(ctx, "find", mustArgs(t, map[string]any{"pattern": "*"}))
	if err != nil || !res.OK {
		t.Fatalf("find failed: res=%+v err=%v", res, err)
	}
	if strings.Contains(res.Stdout, ".git") || strings.Contains(res.Stdout, "node_modules") {
		t.Fatalf("find should skip ignored dirs: %q", res.Stdout)
	}
	if !strings.Contains(res.Stdout, "z_file.go") || !strings.Contains(res.Stdout, "a_dir/inner.txt") {
		t.Fatalf("find missing expected files: %q", res.Stdout)
	}

	// rg finds pattern (both binary and pure-Go fallback).
	res, err = reg.Execute(ctx, "rg", mustArgs(t, map[string]any{"pattern": "needle_token", "glob": "*.go"}))
	if err != nil || !res.OK || !strings.Contains(res.Stdout, "z_file.go") {
		t.Fatalf("rg failed: res=%+v err=%v", res, err)
	}
	fallbackRes, err := runRGFallback(ctx, "needle_token", dir, "*.txt", true, 1, 10)
	if err != nil || !fallbackRes.OK || !strings.Contains(fallbackRes.Stdout, "inner.txt") {
		t.Fatalf("rg fallback failed: res=%+v err=%v", fallbackRes, err)
	}
}

func TestTodoAndMediaTools(t *testing.T) {
	dir := t.TempDir()
	var captured []TodoItem
	todo := NewTodoTool(func(items []TodoItem) error {
		captured = items
		return nil
	})
	res, err := todo.Execute(context.Background(), mustArgs(t, map[string]any{
		"todos": []TodoItem{{Text: "write code", Status: "in_progress"}},
	}))
	if err != nil || !res.OK || len(captured) != 1 || len(todo.Snapshot()) != 1 {
		t.Fatalf("todo failed: res=%+v err=%v captured=%+v", res, err, captured)
	}
	res, err = todo.Execute(context.Background(), `{"todos":[{"text":"x","status":"bad"}]}`)
	if err != nil || res.OK {
		t.Fatalf("expected invalid status error, got res=%+v err=%v", res, err)
	}

	// attach_file & view_image.
	pngBytes, _ := base64.StdEncoding.DecodeString("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
	imgPath := filepath.Join(dir, "tiny.png")
	if err := os.WriteFile(imgPath, pngBytes, 0o644); err != nil {
		t.Fatalf("write png: %v", err)
	}
	reg := DefaultRegistry(Options{Cwd: dir})
	res, err = reg.Execute(context.Background(), "attach_file", mustArgs(t, map[string]any{"path": "tiny.png", "label": "dot"}))
	if err != nil || !res.OK || len(res.Attachments) != 1 || res.Attachments[0] != imgPath {
		t.Fatalf("attach_file failed: res=%+v err=%v", res, err)
	}
	res, err = reg.Execute(context.Background(), "view_image", mustArgs(t, map[string]any{"path": "tiny.png"}))
	if err != nil || !res.OK || len(res.Images) != 1 || res.Images[0].MimeType != "image/png" {
		t.Fatalf("view_image failed: res=%+v err=%v", res, err)
	}
}

func TestBashAndPythonTools(t *testing.T) {
	dir := t.TempDir()
	k := kernel.NewRunner(kernel.RunnerConfig{CWD: dir})
	bg := background.NewManager()
	defer bg.Close()
	reg := DefaultRegistry(Options{Cwd: dir, Kernel: k, Background: bg})
	ctx := context.Background()

	// Foreground bash.
	res, err := reg.Execute(ctx, "bash", mustArgs(t, map[string]any{"command": "echo hi-go"}))
	if err != nil || !res.OK || !strings.Contains(res.Stdout, "hi-go") {
		t.Fatalf("bash fg failed: res=%+v err=%v", res, err)
	}

	// Background bash + wait + jobs.
	res, err = reg.Execute(ctx, "bash", mustArgs(t, map[string]any{"command": "echo bg-done", "background": true}))
	if err != nil || !res.OK || !strings.Contains(res.Stdout, "id=1") {
		t.Fatalf("bash bg start failed: res=%+v err=%v", res, err)
	}
	res, err = reg.Execute(ctx, "bash", mustArgs(t, map[string]any{"action": "wait", "id": "1", "timeout": 5}))
	if err != nil || !res.OK || !strings.Contains(res.Stdout, "bg-done") {
		t.Fatalf("bash wait failed: res=%+v err=%v", res, err)
	}
	res, err = reg.Execute(ctx, "bash", mustArgs(t, map[string]any{"action": "jobs"}))
	if err != nil || !res.OK || !strings.Contains(res.Stdout, "id=1") {
		t.Fatalf("bash jobs failed: res=%+v err=%v", res, err)
	}

	// Python escape hatch.
	res, err = reg.Execute(ctx, "python", mustArgs(t, map[string]any{"code": "print(21 * 2)", "timeout": 10}))
	if err != nil || !res.OK || !strings.Contains(res.Stdout, "42") {
		t.Fatalf("python escape hatch failed: res=%+v err=%v", res, err)
	}
}
