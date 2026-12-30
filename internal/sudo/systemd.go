package sudo

import (
	"fmt"
	"net"
	"os"
	"os/user"
	"strconv"
	"strings"
	"syscall"
)

// SystemdListeners inspects systemd socket activation environment variables
// (LISTEN_PID, LISTEN_FDS, LISTEN_FDNAMES) and returns a map from FD name to
// net.Listener. If the process was not socket-activated, activated is false.
// Per sd_listen_fds(3), the env vars are cleared so child processes do not
// inherit them.
func SystemdListeners() (map[string]net.Listener, bool, error) {
	pidStr := os.Getenv("LISTEN_PID")
	fdsStr := os.Getenv("LISTEN_FDS")
	if pidStr == "" || fdsStr == "" {
		return nil, false, nil
	}
	pid, err := strconv.Atoi(pidStr)
	if err != nil || pid != os.Getpid() {
		return nil, false, nil
	}
	nfds, err := strconv.Atoi(fdsStr)
	if err != nil || nfds < 1 {
		return nil, false, nil
	}
	namesRaw := os.Getenv("LISTEN_FDNAMES")
	var names []string
	if namesRaw != "" {
		names = strings.Split(namesRaw, ":")
	}

	// Clear env vars per sd_listen_fds(3).
	_ = os.Unsetenv("LISTEN_PID")
	_ = os.Unsetenv("LISTEN_FDS")
	_ = os.Unsetenv("LISTEN_FDNAMES")

	listeners := make(map[string]net.Listener, nfds)
	for i := 0; i < nfds; i++ {
		fd := 3 + i
		syscall.CloseOnExec(fd)
		name := fmt.Sprintf("fd%d", fd)
		if i < len(names) && names[i] != "" {
			name = names[i]
		}
		f := os.NewFile(uintptr(fd), name)
		ln, err := net.FileListener(f)
		_ = f.Close()
		if err != nil {
			for _, existing := range listeners {
				_ = existing.Close()
			}
			return nil, true, fmt.Errorf("systemd listener %q (fd %d): %w", name, fd, err)
		}
		listeners[name] = ln
	}
	return listeners, true, nil
}

// DefaultBinaryPath is the default path for the Go companion daemon binary.
const DefaultBinaryPath = "/usr/local/bin/quartz-go"

// SystemdUnitOptions parameterizes the sudo broker/web systemd unit templates.
type SystemdUnitOptions struct {
	BinaryPath  string
	SocketGroup string
	WebUser     string
	WebGroup    string
	ConfigFile  string
	NotifyFile  string
	IdleTimeout string
}

// DefaultSocketGroup returns the current user's primary group name, falling
// back to "<user>" if it cannot be resolved.
func DefaultSocketGroup() string {
	u, err := user.Current()
	if err == nil && u.Gid != "" {
		if g, gerr := user.LookupGroupId(u.Gid); gerr == nil && strings.TrimSpace(g.Name) != "" {
			return g.Name
		}
		if strings.TrimSpace(u.Username) != "" {
			return u.Username
		}
	}
	return "<user>"
}

func (o SystemdUnitOptions) withDefaults() SystemdUnitOptions {
	if strings.TrimSpace(o.BinaryPath) == "" {
		o.BinaryPath = DefaultBinaryPath
	}
	if strings.TrimSpace(o.SocketGroup) == "" {
		o.SocketGroup = DefaultSocketGroup()
	}
	if strings.TrimSpace(o.WebUser) == "" {
		o.WebUser = "sudobroker"
	}
	if strings.TrimSpace(o.WebGroup) == "" {
		o.WebGroup = o.WebUser
	}
	if strings.TrimSpace(o.ConfigFile) == "" {
		o.ConfigFile = DefaultConfigFile
	}
	if strings.TrimSpace(o.NotifyFile) == "" {
		o.NotifyFile = DefaultNotifyFile
	}
	if strings.TrimSpace(o.IdleTimeout) == "" {
		o.IdleTimeout = "60s"
	}
	return o
}

// RenderBrokerSocketUnit renders the combined broker socket unit template with
// parameterized SocketGroup and WebGroup.
func RenderBrokerSocketUnit(opts SystemdUnitOptions) string {
	o := opts.withDefaults()
	return fmt.Sprintf(`[Unit]
Description=Quartz Sudo Broker IPC Sockets (req + ctrl)

[Socket]
ListenStream=/run/quartz-sudo/req.sock
SocketUser=root
SocketGroup=%s
SocketMode=0660
FileDescriptorName=req

[Socket]
ListenStream=/run/quartz-sudo/ctrl.sock
SocketUser=root
SocketGroup=%s
SocketMode=0660
FileDescriptorName=ctrl

[Install]
WantedBy=sockets.target
`, o.SocketGroup, o.WebGroup)
}

// RenderBrokerReqSocketUnit renders the request socket unit template with a
// parameterized SocketGroup.
func RenderBrokerReqSocketUnit(opts SystemdUnitOptions) string {
	o := opts.withDefaults()
	return fmt.Sprintf(`[Unit]
Description=Quartz Sudo Broker Request Socket

[Socket]
ListenStream=/run/quartz-sudo/req.sock
SocketUser=root
SocketGroup=%s
SocketMode=0660
FileDescriptorName=req
Service=quartz-sudo-broker.service

[Install]
WantedBy=sockets.target
`, o.SocketGroup)
}

// RenderBrokerServiceUnit renders the broker service unit template.
func RenderBrokerServiceUnit(opts SystemdUnitOptions) string {
	o := opts.withDefaults()
	return fmt.Sprintf(`[Unit]
Description=Quartz Privileged Sudo Broker Daemon (Go, socket-activated)
Requires=quartz-sudo-broker-req.socket quartz-sudo-broker-ctrl.socket
After=quartz-sudo-broker-req.socket quartz-sudo-broker-ctrl.socket

[Service]
Type=simple
User=root
ExecStart=%s sudo broker --config %s --idle-timeout %s
PrivateNetwork=yes
ProtectHome=read-only
NoNewPrivileges=no
Restart=on-failure
RestartSec=2s
`, o.BinaryPath, o.ConfigFile, o.IdleTimeout)
}

// RenderWebServiceUnit renders the web approval service unit template.
func RenderWebServiceUnit(opts SystemdUnitOptions) string {
	o := opts.withDefaults()
	return fmt.Sprintf(`[Unit]
Description=Quartz Sudo WebAuthn Approval Web UI (Go, socket-activated)
Requires=quartz-sudo-web.socket
After=quartz-sudo-web.socket

[Service]
Type=simple
User=%s
Group=%s
ExecStart=%s sudo web --config %s --notify-config %s --idle-timeout %s
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadOnlyPaths=/etc/quartz-sudo
Restart=on-failure
RestartSec=2s
`, o.WebUser, o.WebGroup, o.BinaryPath, o.ConfigFile, o.NotifyFile, o.IdleTimeout)
}

// Static systemd unit templates for socket-activated, zero-idle-RAM deployment.
// Replace <user> with your primary group (or use RenderBrokerReqSocketUnit).
//
// Install under /etc/systemd/system/ and run:
//   sudo systemctl daemon-reload
//   sudo systemctl enable --now quartz-sudo-broker.socket quartz-sudo-web.socket
const (
	BrokerSocketUnit = `[Unit]
Description=Quartz Sudo Broker IPC Sockets (req + ctrl)

[Socket]
ListenStream=/run/quartz-sudo/req.sock
SocketUser=root
SocketGroup=<user>
SocketMode=0660
FileDescriptorName=req

[Socket]
ListenStream=/run/quartz-sudo/ctrl.sock
SocketUser=root
SocketGroup=sudobroker
SocketMode=0660
FileDescriptorName=ctrl

[Install]
WantedBy=sockets.target
`

	// Note: systemd only supports one FileDescriptorName per .socket unit, so
	// in production split req.sock and ctrl.sock into two .socket units that
	// both point Service=quartz-sudo-broker.service.
	BrokerReqSocketUnit = `[Unit]
Description=Quartz Sudo Broker Request Socket

[Socket]
ListenStream=/run/quartz-sudo/req.sock
SocketUser=root
SocketGroup=<user>
SocketMode=0660
FileDescriptorName=req
Service=quartz-sudo-broker.service

[Install]
WantedBy=sockets.target
`

	BrokerCtrlSocketUnit = `[Unit]
Description=Quartz Sudo Broker Control Socket

[Socket]
ListenStream=/run/quartz-sudo/ctrl.sock
SocketUser=root
SocketGroup=sudobroker
SocketMode=0660
FileDescriptorName=ctrl
Service=quartz-sudo-broker.service

[Install]
WantedBy=sockets.target
`

	BrokerServiceUnit = `[Unit]
Description=Quartz Privileged Sudo Broker Daemon (Go, socket-activated)
Requires=quartz-sudo-broker-req.socket quartz-sudo-broker-ctrl.socket
After=quartz-sudo-broker-req.socket quartz-sudo-broker-ctrl.socket

[Service]
Type=simple
User=root
ExecStart=/usr/local/bin/quartz-go sudo broker --config /etc/quartz-sudo/config.json --idle-timeout 60s
PrivateNetwork=yes
ProtectHome=read-only
NoNewPrivileges=no
Restart=on-failure
RestartSec=2s
`

	WebSocketUnit = `[Unit]
Description=Quartz Sudo Web Approval Socket

[Socket]
ListenStream=/run/quartz-sudo-web/web.sock
SocketUser=sudobroker
SocketGroup=sudobroker
SocketMode=0600
FileDescriptorName=web
Service=quartz-sudo-web.service

[Install]
WantedBy=sockets.target
`

	WebServiceUnit = `[Unit]
Description=Quartz Sudo WebAuthn Approval Web UI (Go, socket-activated)
Requires=quartz-sudo-web.socket
After=quartz-sudo-web.socket

[Service]
Type=simple
User=sudobroker
Group=sudobroker
ExecStart=/usr/local/bin/quartz-go sudo web --config /etc/quartz-sudo/config.json --notify-config /etc/quartz-sudo/notify.json --idle-timeout 60s
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadOnlyPaths=/etc/quartz-sudo
Restart=on-failure
RestartSec=2s
`
)
