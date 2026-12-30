package ops

import (
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"runtime"
	"strconv"
	"time"

	"github.com/danielwijaya93/quartz/internal/sudo"
)

// SudoRestart ensures runtime socket directories exist with the right ownership
// and cleanly restarts the quartz-sudo broker and web daemons (launchd on macOS,
// systemd on Linux). Must be run as root (`sudo quartz sudo restart`).
func SudoRestart(stdout, stderr io.Writer) int {
	if os.Geteuid() != 0 {
		fmt.Fprintln(stderr, "Error: `quartz sudo restart` requires root. Re-run with: sudo quartz sudo restart")
		return 1
	}

	if runtime.GOOS == "darwin" {
		return restartSudoDarwin(stdout, stderr)
	}
	return restartSudoLinux(stdout, stderr)
}

func ensureDirOwned(dir string, mode os.FileMode, groupName string) error {
	if err := os.MkdirAll(dir, mode); err != nil {
		return err
	}
	if groupName != "" {
		if grp, err := user.LookupGroup(groupName); err == nil {
			if gid, err := strconv.Atoi(grp.Gid); err == nil {
				_ = os.Chown(dir, 0, gid)
			}
		}
	}
	return os.Chmod(dir, mode)
}

func restartSudoDarwin(stdout, stderr io.Writer) int {
	webDir := filepath.Dir(sudo.DefaultWebSock)
	if err := ensureDirOwned(webDir, 0o770, "_www"); err != nil {
		fmt.Fprintf(stderr, "Error creating %s: %v\n", webDir, err)
		return 1
	}
	runDir := filepath.Dir(sudo.DefaultReqSock)
	if err := ensureDirOwned(runDir, 0o755, "wheel"); err != nil {
		fmt.Fprintf(stderr, "Error creating %s: %v\n", runDir, err)
		return 1
	}

	daemons := []struct {
		label string
		plist string
	}{
		{"com.quartz.sudo.broker", "/Library/LaunchDaemons/com.quartz.sudo.broker.plist"},
		{"com.quartz.sudo.web", "/Library/LaunchDaemons/com.quartz.sudo.web.plist"},
	}

	for i, d := range daemons {
		if i == 1 {
			time.Sleep(500 * time.Millisecond)
		}
		target := "system/" + d.label
		cmd := exec.Command("/bin/launchctl", "kickstart", "-k", target)
		if out, err := cmd.CombinedOutput(); err != nil {
			// If unloaded, try bootstrapping the plist.
			if _, statErr := os.Stat(d.plist); statErr == nil {
				boot := exec.Command("/bin/launchctl", "bootstrap", "system", d.plist)
				if bOut, bErr := boot.CombinedOutput(); bErr != nil {
					fmt.Fprintf(stderr, "Error restarting %s: %v\n%s%s\n", d.label, bErr, string(out), string(bOut))
					return 1
				}
			} else {
				fmt.Fprintf(stderr, "Error restarting %s: %v\n%s\n", d.label, err, string(out))
				return 1
			}
		}
		fmt.Fprintf(stdout, "[OK] Restarted %s\n", d.label)
	}
	return 0
}

func restartSudoLinux(stdout, stderr io.Writer) int {
	if out, err := exec.Command("systemctl", "daemon-reload").CombinedOutput(); err != nil {
		fmt.Fprintf(stderr, "Error running systemctl daemon-reload: %v\n%s\n", err, string(out))
		return 1
	}
	units := []string{"quartz-sudo-broker.service", "quartz-sudo-web.service"}
	for _, u := range units {
		if out, err := exec.Command("systemctl", "restart", u).CombinedOutput(); err != nil {
			fmt.Fprintf(stderr, "Error restarting %s: %v\n%s\n", u, err, string(out))
			return 1
		}
		fmt.Fprintf(stdout, "[OK] Restarted %s\n", u)
	}
	return 0
}
