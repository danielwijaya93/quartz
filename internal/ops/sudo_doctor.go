package ops

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"github.com/danielwijaya93/quartz/internal/sudo"
)

// SudoDoctorOptions configures SudoDoctor.
type SudoDoctorOptions struct {
	ConfigFile      string
	CredentialsFile string
	ReqSock         string
	CtrlSock        string
	Timeout         time.Duration
}

// SudoDoctor checks /etc/quartz-sudo/config.json, /etc/quartz-sudo/credentials.json
// (enrolled passkey count and 0600 permissions), /run/quartz-sudo/req.sock live IPC ping,
// and /run/quartz-sudo/ctrl.sock existence.
// It prints a [PASS]/[WARN]/[FAIL] report to out and returns 0 if no check failed.
func SudoDoctor(opts SudoDoctorOptions, out io.Writer) int {
	cfgPath := strings.TrimSpace(opts.ConfigFile)
	if cfgPath == "" {
		cfgPath = sudo.DefaultConfigFile
	}
	credsPath := strings.TrimSpace(opts.CredentialsFile)
	if credsPath == "" {
		credsPath = sudo.DefaultCredentialsFile
	}
	reqSock := strings.TrimSpace(opts.ReqSock)
	if reqSock == "" {
		reqSock = sudo.DefaultReqSock
	}
	ctrlSock := strings.TrimSpace(opts.CtrlSock)
	if ctrlSock == "" {
		ctrlSock = sudo.DefaultCtrlSock
	}
	timeout := opts.Timeout
	if timeout <= 0 {
		timeout = 5 * time.Second
	}

	report := Report{
		Title: "Quartz sudo doctor",
	}

	// 1. config.json
	checkSudoConfig(&report, cfgPath)

	// 2. credentials.json (permissions + enrolled passkey count)
	checkSudoCredentials(&report, credsPath)

	// 3. req.sock live IPC ping
	checkSudoReqSock(&report, reqSock, timeout)

	// 4. ctrl.sock existence
	checkSudoCtrlSock(&report, ctrlSock)

	// 5. web_sock runtime directory (catches ephemeral /var/run wipe on macOS reboot)
	if strings.TrimSpace(opts.ReqSock) == "" {
		checkSudoWebDir(&report, filepath.Dir(sudo.DefaultWebSock))
	}

	report.FormatTo(out)
	if report.OK() {
		return 0
	}
	return 1
}

func checkSudoConfig(report *Report, path string) {
	data, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, os.ErrPermission) {
			report.Add("config", StatusWarn,
				fmt.Sprintf("permission denied reading %s", path),
				"Re-run with `sudo quartz sudo doctor`.")
			return
		}
		report.Add("config", StatusFail,
			fmt.Sprintf("cannot read %s: %v", path, err),
			"Run `sudo quartz sudo setup` or create config.json.")
		return
	}
	var cfg map[string]any
	if err := json.Unmarshal(data, &cfg); err != nil {
		report.Add("config", StatusFail,
			fmt.Sprintf("invalid JSON in %s: %v", path, err),
			"Fix JSON syntax in config.json.")
		return
	}
	detail := fmt.Sprintf("%s valid", path)
	if origin, ok := cfg["origin"].(string); ok && origin != "" {
		detail = fmt.Sprintf("%s valid (origin=%s)", path, origin)
	}
	report.Add("config", StatusPass, detail, "")
}

func checkSudoCredentials(report *Report, path string) {
	info, err := os.Stat(path)
	if err != nil {
		if errors.Is(err, os.ErrPermission) {
			report.Add("credentials", StatusWarn,
				fmt.Sprintf("permission denied inspecting %s", path),
				"Re-run with `sudo quartz sudo doctor` to inspect enrolled passkeys.")
			return
		}
		if errors.Is(err, os.ErrNotExist) {
			report.Add("credentials", StatusWarn,
				fmt.Sprintf("%s not found (no passkeys enrolled yet)", path),
				"Run `sudo quartz sudo enroll` to register a phone passkey.")
			return
		}
		report.Add("credentials", StatusFail,
			fmt.Sprintf("cannot stat %s: %v", path, err),
			"Check file permissions on /etc/quartz-sudo/.")
		return
	}

	mode := info.Mode().Perm()
	if mode&0o077 != 0 {
		report.Add("credentials_perms", StatusWarn,
			fmt.Sprintf("%s has overly permissive mode %04o (expected 0600)", path, mode),
			fmt.Sprintf("Run: chmod 0600 %s", path))
	} else {
		report.Add("credentials_perms", StatusPass,
			fmt.Sprintf("%s mode %04o", path, mode),
			"")
	}

	creds, err := sudo.LoadCredentials(path)
	if err != nil {
		if errors.Is(err, os.ErrPermission) {
			report.Add("credentials", StatusWarn,
				fmt.Sprintf("permission denied reading %s", path),
				"Re-run with `sudo quartz sudo doctor`.")
			return
		}
		report.Add("credentials", StatusFail,
			fmt.Sprintf("cannot load %s: %v", path, err),
			"Inspect credentials.json format.")
		return
	}
	if len(creds) == 0 {
		report.Add("credentials", StatusWarn,
			fmt.Sprintf("0 passkeys enrolled in %s", path),
			"Run `sudo quartz sudo enroll` to register a passkey.")
		return
	}
	report.Add("credentials", StatusPass,
		fmt.Sprintf("%d passkey(s) enrolled in %s", len(creds), path),
		"")
}

func checkSudoReqSock(report *Report, path string, timeout time.Duration) {
	info, err := os.Stat(path)
	if err != nil {
		report.Add("req.sock", StatusFail,
			fmt.Sprintf("cannot stat %s: %v", path, err),
			"Start quartz-sudo-broker.service (or enable quartz-sudo-broker-req.socket).")
		return
	}
	if info.Mode()&os.ModeSocket == 0 {
		report.Add("req.sock", StatusFail,
			fmt.Sprintf("%s is not a Unix socket", path),
			"Restart quartz-sudo-broker.service.")
		return
	}
	res, err := sudo.IPCCall(path, map[string]any{"action": "ping"}, timeout)
	if err != nil {
		report.Add("req.sock", StatusFail,
			fmt.Sprintf("IPC ping failed on %s: %v", path, err),
			"Check `journalctl -u quartz-sudo-broker -n 30`.")
		return
	}
	ok, _ := res["ok"].(bool)
	if !ok {
		report.Add("req.sock", StatusFail,
			fmt.Sprintf("IPC ping returned non-ok response on %s: %v", path, res),
			"Check `journalctl -u quartz-sudo-broker -n 30`.")
		return
	}
	report.Add("req.sock", StatusPass,
		fmt.Sprintf("IPC ping ok on %s", path),
		"")
}

func checkSudoCtrlSock(report *Report, path string) {
	info, err := os.Stat(path)
	if err != nil {
		report.Add("ctrl.sock", StatusFail,
			fmt.Sprintf("cannot stat %s: %v", path, err),
			"Start quartz-sudo-broker.service (or enable quartz-sudo-broker-ctrl.socket).")
		return
	}
	if info.Mode()&os.ModeSocket == 0 {
		report.Add("ctrl.sock", StatusFail,
			fmt.Sprintf("%s is not a Unix socket", path),
			"Restart quartz-sudo-broker.service.")
		return
	}
	report.Add("ctrl.sock", StatusPass,
		fmt.Sprintf("socket exists at %s", path),
		"")
}

func checkSudoWebDir(report *Report, dir string) {
	info, err := os.Stat(dir)
	if err != nil {
		if errors.Is(err, os.ErrPermission) {
			report.Add("web_sock_dir", StatusPass,
				fmt.Sprintf("%s exists (restricted permissions)", dir),
				"")
			return
		}
		if runtime.GOOS == "darwin" {
			report.Add("web_sock_dir", StatusFail,
				fmt.Sprintf("%s missing (macOS clears /var/run on reboot; _www cannot recreate it)", dir),
				fmt.Sprintf("Restart com.quartz.sudo.broker or run: sudo mkdir -p %s && sudo chown root:_www %s && sudo chmod 0770 %s && sudo launchctl kickstart -k system/com.quartz.sudo.web", dir, dir, dir))
			return
		}
		report.Add("web_sock_dir", StatusWarn,
			fmt.Sprintf("%s not present yet (systemd creates it on demand)", dir),
			"Start quartz-sudo-web.service if not using socket activation.")
		return
	}
	if !info.IsDir() {
		report.Add("web_sock_dir", StatusFail,
			fmt.Sprintf("%s exists but is not a directory", dir),
			fmt.Sprintf("Remove %s and restart quartz-sudo-broker.", dir))
		return
	}
	report.Add("web_sock_dir", StatusPass,
		fmt.Sprintf("runtime directory exists at %s", dir),
		"")
}
