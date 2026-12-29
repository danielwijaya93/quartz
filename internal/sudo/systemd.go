package sudo

import (
	"fmt"
	"net"
	"os"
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

// Systemd unit templates for socket-activated, zero-idle-RAM deployment.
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
SocketGroup=danielwijaya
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
SocketGroup=danielwijaya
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
ExecStart=/usr/local/bin/quartz sudo broker --config /etc/quartz-sudo/config.json --idle-timeout 60s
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
ExecStart=/usr/local/bin/quartz sudo web --config /etc/quartz-sudo/config.json --notify-config /etc/quartz-sudo/notify.json --idle-timeout 60s
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadOnlyPaths=/etc/quartz-sudo
Restart=on-failure
RestartSec=2s
`
)
