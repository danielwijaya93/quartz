package ops

import (
	"bytes"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

func TestSudoRestartRequiresRoot(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("running as root; non-root guard cannot be exercised")
	}
	var stdout, stderr bytes.Buffer
	code := SudoRestart(&stdout, &stderr)
	if code != 1 {
		t.Fatalf("expected exit code 1 for non-root, got %d", code)
	}
	if !strings.Contains(stderr.String(), "requires root") {
		t.Fatalf("expected root error message, got %q", stderr.String())
	}
	if stdout.Len() != 0 {
		t.Fatalf("expected empty stdout, got %q", stdout.String())
	}
}

func TestEnsureDirOwned(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "nested", "sockdir")
	if err := ensureDirOwned(dir, 0o750, ""); err != nil {
		t.Fatalf("ensureDirOwned empty group: %v", err)
	}
	info, err := os.Stat(dir)
	if err != nil {
		t.Fatalf("stat dir: %v", err)
	}
	if !info.IsDir() {
		t.Fatalf("expected directory")
	}
	if got := info.Mode().Perm(); got != 0o750 {
		t.Fatalf("got mode %o, want 0750", got)
	}

	// Non-existent group is ignored gracefully while permissions are still updated.
	if err := ensureDirOwned(dir, 0o700, "nonexistent-quartz-group-xyz"); err != nil {
		t.Fatalf("ensureDirOwned unknown group: %v", err)
	}
	info, err = os.Stat(dir)
	if err != nil {
		t.Fatalf("stat dir after chmod: %v", err)
	}
	if got := info.Mode().Perm(); got != 0o700 {
		t.Fatalf("got mode %o, want 0700", got)
	}

	// Blocked by a regular file returns an error.
	blocker := filepath.Join(t.TempDir(), "file")
	if err := os.WriteFile(blocker, []byte("x"), 0o600); err != nil {
		t.Fatalf("write blocker: %v", err)
	}
	if err := ensureDirOwned(filepath.Join(blocker, "child"), 0o750, ""); err == nil {
		t.Fatal("expected error when parent path is a regular file")
	}
}

func TestWaitForSocket(t *testing.T) {
	dir := t.TempDir()
	sockPath := filepath.Join(dir, "ctrl.sock")
	ln, err := net.Listen("unix", sockPath)
	if err != nil {
		t.Fatalf("listen unix: %v", err)
	}
	defer ln.Close()

	start := time.Now()
	waitForSocket(sockPath, 2*time.Second)
	if elapsed := time.Since(start); elapsed > 500*time.Millisecond {
		t.Fatalf("waitForSocket took too long for existing socket: %v", elapsed)
	}

	// Regular file is not a socket and should time out quickly.
	regFile := filepath.Join(dir, "not-a-socket")
	if err := os.WriteFile(regFile, []byte("x"), 0o600); err != nil {
		t.Fatalf("write reg file: %v", err)
	}
	start = time.Now()
	waitForSocket(regFile, 60*time.Millisecond)
	if elapsed := time.Since(start); elapsed < 50*time.Millisecond {
		t.Fatalf("expected waitForSocket to wait until timeout for regular file, took %v", elapsed)
	}
}

func installFakeSystemctl(t *testing.T, scriptBody string) {
	t.Helper()
	binDir := t.TempDir()
	path := filepath.Join(binDir, "systemctl")
	if err := os.WriteFile(path, []byte("#!/bin/sh\n"+scriptBody+"\n"), 0o755); err != nil {
		t.Fatalf("write fake systemctl: %v", err)
	}
	t.Setenv("PATH", binDir+string(os.PathListSeparator)+os.Getenv("PATH"))
}

func TestRestartSudoLinux(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell script fake systemctl requires POSIX")
	}

	t.Run("daemon-reload failure", func(t *testing.T) {
		installFakeSystemctl(t, `
if [ "$1" = "daemon-reload" ]; then
  echo "reload failed" >&2
  exit 1
fi
exit 0
`)
		var stdout, stderr bytes.Buffer
		if code := restartSudoLinux(&stdout, &stderr); code != 1 {
			t.Fatalf("got code %d, want 1", code)
		}
		if !strings.Contains(stderr.String(), "daemon-reload") {
			t.Fatalf("unexpected stderr: %q", stderr.String())
		}
	})

	t.Run("no units installed", func(t *testing.T) {
		installFakeSystemctl(t, `
case "$1" in
  daemon-reload) exit 0 ;;
  cat|is-active) exit 1 ;;
  *) exit 0 ;;
esac
`)
		var stdout, stderr bytes.Buffer
		if code := restartSudoLinux(&stdout, &stderr); code != 1 {
			t.Fatalf("got code %d, want 1", code)
		}
		if !strings.Contains(stdout.String(), "[SKIP] quartz-sudo-broker.service") ||
			!strings.Contains(stdout.String(), "[SKIP] quartz-sudo-web.service") {
			t.Fatalf("expected skip lines, got stdout=%q", stdout.String())
		}
		if !strings.Contains(stderr.String(), "no quartz-sudo systemd units are installed") {
			t.Fatalf("unexpected stderr: %q", stderr.String())
		}
	})

	t.Run("both units restarted", func(t *testing.T) {
		installFakeSystemctl(t, `
case "$1" in
  daemon-reload|cat|is-active|restart) exit 0 ;;
  *) exit 1 ;;
esac
`)
		var stdout, stderr bytes.Buffer
		if code := restartSudoLinux(&stdout, &stderr); code != 0 {
			t.Fatalf("got code %d, want 0 (stderr=%q)", code, stderr.String())
		}
		if !strings.Contains(stdout.String(), "[OK] Restarted quartz-sudo-broker.service") ||
			!strings.Contains(stdout.String(), "[OK] Restarted quartz-sudo-web.service") {
			t.Fatalf("unexpected stdout: %q", stdout.String())
		}
	})

	t.Run("one unit installed one skipped", func(t *testing.T) {
		installFakeSystemctl(t, `
case "$1" in
  daemon-reload) exit 0 ;;
  cat)
    [ "$2" = "quartz-sudo-broker.service" ] && exit 0
    exit 1
    ;;
  is-active) exit 1 ;;
  restart) exit 0 ;;
  *) exit 1 ;;
esac
`)
		var stdout, stderr bytes.Buffer
		if code := restartSudoLinux(&stdout, &stderr); code != 0 {
			t.Fatalf("got code %d, want 0 (stderr=%q)", code, stderr.String())
		}
		if !strings.Contains(stdout.String(), "[OK] Restarted quartz-sudo-broker.service") ||
			!strings.Contains(stdout.String(), "[SKIP] quartz-sudo-web.service") {
			t.Fatalf("unexpected stdout: %q", stdout.String())
		}
	})

	t.Run("restart failure", func(t *testing.T) {
		installFakeSystemctl(t, `
case "$1" in
  daemon-reload|cat) exit 0 ;;
  restart)
    echo "unit failed" >&2
    exit 1
    ;;
  *) exit 1 ;;
esac
`)
		var stdout, stderr bytes.Buffer
		if code := restartSudoLinux(&stdout, &stderr); code != 1 {
			t.Fatalf("got code %d, want 1", code)
		}
		if !strings.Contains(stderr.String(), "Error restarting quartz-sudo-broker.service") {
			t.Fatalf("unexpected stderr: %q", stderr.String())
		}
	})
}
