package ops

import (
	"fmt"
	"os/user"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/danielwijaya93/quartz/internal/sudo"
)

// UnitOpts configures systemd unit generation for new-user installs.
type UnitOpts struct {
	BinaryPath   string
	Name         string
	User         string
	Group        string
	WebUser      string
	WebGroup     string
	Inbox        string
	JMAPURL      string
	PasswordFile string
	StateDB      string
	ProxySocket  string
	AllowSenders []string
	AllowedUIDs  []uint32
	ConfigFile   string
	NotifyFile   string
	ReqSock      string
	CtrlSock     string
	WebSock      string
	IdleTimeout  string
	WithSocket   bool
	ACPDirect    bool
}

func (o UnitOpts) withDefaults() UnitOpts {
	if strings.TrimSpace(o.BinaryPath) == "" {
		o.BinaryPath = "/usr/local/bin/quartz-go"
	}
	if strings.TrimSpace(o.Name) == "" {
		o.Name = "email"
	}
	if strings.TrimSpace(o.WebUser) == "" {
		o.WebUser = "sudobroker"
	}
	if strings.TrimSpace(o.WebGroup) == "" {
		o.WebGroup = o.WebUser
	}
	if strings.TrimSpace(o.ConfigFile) == "" {
		o.ConfigFile = sudo.DefaultConfigFile
	}
	if strings.TrimSpace(o.NotifyFile) == "" {
		o.NotifyFile = sudo.DefaultNotifyFile
	}
	if strings.TrimSpace(o.ReqSock) == "" {
		o.ReqSock = sudo.DefaultReqSock
	}
	if strings.TrimSpace(o.CtrlSock) == "" {
		o.CtrlSock = sudo.DefaultCtrlSock
	}
	if strings.TrimSpace(o.WebSock) == "" {
		o.WebSock = sudo.DefaultWebSock
	}
	if strings.TrimSpace(o.IdleTimeout) == "" {
		o.IdleTimeout = "60s"
	}
	return o
}

// GenerateSystemdUnits renders systemd unit files keyed by filename for the given kind:
// "channel-email", "channel-proxy", "sudo-broker", or "sudo-web".
// All generated units invoke opts.BinaryPath (default /usr/local/bin/quartz-go).
func GenerateSystemdUnits(kind string, opts UnitOpts) (map[string]string, error) {
	o := opts.withDefaults()
	switch strings.ToLower(strings.TrimSpace(kind)) {
	case "channel-email":
		return generateChannelEmailUnits(o)
	case "channel-proxy":
		return generateChannelProxyUnits(o), nil
	case "sudo-broker":
		return generateSudoBrokerUnits(o), nil
	case "sudo-web":
		return generateSudoWebUnits(o), nil
	default:
		return nil, fmt.Errorf("unknown systemd unit kind %q (expected channel-email, channel-proxy, sudo-broker, or sudo-web)", kind)
	}
}

func isQuartzGoBinary(binaryPath string) bool {
	base := strings.ToLower(filepath.Base(strings.TrimSpace(binaryPath)))
	return base == "quartz-go" || base == "quartz-go.exe"
}

func generateChannelEmailUnits(o UnitOpts) (map[string]string, error) {
	if isQuartzGoBinary(o.BinaryPath) && !o.ACPDirect {
		return nil, fmt.Errorf("quartz-go only supports --acp-direct email relays; set ACPDirect (--acp-direct) or use the Python 'quartz' CLI binary")
	}

	args := []string{o.BinaryPath, "channel", "email"}
	if o.ACPDirect {
		args = append(args, "--acp-direct")
	}
	if o.ProxySocket != "" {
		args = append(args, "--transport", "mailbox-proxy", "--proxy-socket", o.ProxySocket)
	} else {
		if o.JMAPURL != "" {
			args = append(args, "--jmap-url", o.JMAPURL)
		}
		if o.PasswordFile != "" {
			args = append(args, "--password-file", o.PasswordFile)
		}
	}
	if o.Inbox != "" {
		args = append(args, "--inbox", o.Inbox)
	}
	if o.StateDB != "" {
		args = append(args, "--state-db", o.StateDB)
	}
	for _, s := range o.AllowSenders {
		if trimmed := strings.TrimSpace(s); trimmed != "" {
			args = append(args, "--allow", trimmed)
		}
	}

	unit := fmt.Sprintf(`[Unit]
Description=Quartz Email Channel Gateway
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=%s
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=default.target
`, strings.Join(args, " "))

	return map[string]string{
		"quartz-channel-email.service": unit,
	}, nil
}

func generateChannelProxyUnits(o UnitOpts) map[string]string {
	svcName := fmt.Sprintf("quartz-proxy-%s", o.Name)
	sockPath := o.ProxySocket
	if sockPath == "" {
		sockPath = fmt.Sprintf("/run/quartz-proxy/%s.sock", o.Name)
	}

	args := []string{o.BinaryPath, "channel", "mailbox-proxy", "--socket", sockPath}
	if len(o.AllowedUIDs) > 0 {
		for _, uid := range o.AllowedUIDs {
			args = append(args, "--allowed-uid", strconv.FormatUint(uint64(uid), 10))
		}
	} else if o.User != "" {
		if u, err := user.Lookup(o.User); err == nil && u.Uid != "" {
			args = append(args, "--allowed-uid", u.Uid)
		}
	}
	if o.Inbox != "" {
		args = append(args, "--inbox", o.Inbox)
	}
	if o.JMAPURL != "" {
		args = append(args, "--jmap-url", o.JMAPURL)
	}
	if o.PasswordFile != "" {
		args = append(args, "--password-file", o.PasswordFile)
	}

	units := make(map[string]string)
	var unitSection string
	if o.WithSocket {
		unitSection = fmt.Sprintf("Requires=%s.socket\nAfter=%s.socket network-online.target", svcName, svcName)
		sockGroup := ""
		if o.Group != "" {
			sockGroup = fmt.Sprintf("SocketGroup=%s\n", o.Group)
		}
		sockUser := ""
		if o.User != "" {
			sockUser = fmt.Sprintf("SocketUser=%s\n", o.User)
		}
		units[svcName+".socket"] = fmt.Sprintf(`[Unit]
Description=Quartz Mailbox Proxy Socket (%s)

[Socket]
ListenStream=%s
%s%sSocketMode=0660
Service=%s.service

[Install]
WantedBy=sockets.target
`, o.Name, sockPath, sockUser, sockGroup, svcName)
	} else {
		unitSection = "After=network-online.target\nWants=network-online.target"
	}

	userLines := ""
	if o.User != "" {
		userLines += fmt.Sprintf("User=%s\n", o.User)
	}
	if o.Group != "" {
		userLines += fmt.Sprintf("Group=%s\n", o.Group)
	}

	units[svcName+".service"] = fmt.Sprintf(`[Unit]
Description=Quartz Mailbox Proxy Service (%s)
%s

[Service]
Type=simple
%sExecStart=%s
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=multi-user.target
`, o.Name, unitSection, userLines, strings.Join(args, " "))

	return units
}

func generateSudoBrokerUnits(o UnitOpts) map[string]string {
	units := make(map[string]string)
	if o.WithSocket {
		reqGroup := o.Group
		if reqGroup == "" {
			reqGroup = "root"
		}
		units["quartz-sudo-broker-req.socket"] = fmt.Sprintf(`[Unit]
Description=Quartz Sudo Broker Request Socket

[Socket]
ListenStream=%s
SocketUser=root
SocketGroup=%s
SocketMode=0660
FileDescriptorName=req
Service=quartz-sudo-broker.service

[Install]
WantedBy=sockets.target
`, o.ReqSock, reqGroup)

		units["quartz-sudo-broker-ctrl.socket"] = fmt.Sprintf(`[Unit]
Description=Quartz Sudo Broker Control Socket

[Socket]
ListenStream=%s
SocketUser=root
SocketGroup=%s
SocketMode=0660
FileDescriptorName=ctrl
Service=quartz-sudo-broker.service

[Install]
WantedBy=sockets.target
`, o.CtrlSock, o.WebGroup)

		units["quartz-sudo-broker.service"] = fmt.Sprintf(`[Unit]
Description=Quartz Privileged Sudo Broker Daemon (Go, socket-activated)
Requires=quartz-sudo-broker-req.socket quartz-sudo-broker-ctrl.socket
After=quartz-sudo-broker-req.socket quartz-sudo-broker-ctrl.socket

[Service]
Type=simple
User=root
ExecStart=%s sudo broker --config %s --idle-timeout %s
PrivateNetwork=yes
PrivateTmp=yes
ProtectHome=read-only
NoNewPrivileges=no
Restart=on-failure
RestartSec=2s
`, o.BinaryPath, o.ConfigFile, o.IdleTimeout)
		return units
	}

	units["quartz-sudo-broker.service"] = fmt.Sprintf(`[Unit]
Description=Quartz Privileged Sudo Broker Daemon (Go)
After=local-fs.target

[Service]
Type=simple
User=root
Group=root
ExecStart=%s sudo broker --config %s
RuntimeDirectory=quartz-sudo
RuntimeDirectoryMode=0755
RuntimeDirectoryPreserve=yes
PrivateNetwork=yes
PrivateTmp=yes
ProtectHome=read-only
NoNewPrivileges=no
Restart=on-failure
RestartSec=2s

[Install]
WantedBy=multi-user.target
`, o.BinaryPath, o.ConfigFile)
	return units
}

func generateSudoWebUnits(o UnitOpts) map[string]string {
	units := make(map[string]string)
	if o.WithSocket {
		units["quartz-sudo-web.socket"] = fmt.Sprintf(`[Unit]
Description=Quartz Sudo Web Approval Socket

[Socket]
ListenStream=%s
SocketUser=%s
SocketGroup=%s
SocketMode=0600
FileDescriptorName=web
Service=quartz-sudo-web.service

[Install]
WantedBy=sockets.target
`, o.WebSock, o.WebUser, o.WebGroup)

		units["quartz-sudo-web.service"] = fmt.Sprintf(`[Unit]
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
CapabilityBoundingSet=
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
Restart=on-failure
RestartSec=2s
`, o.WebUser, o.WebGroup, o.BinaryPath, o.ConfigFile, o.NotifyFile, o.IdleTimeout)
		return units
	}

	units["quartz-sudo-web.service"] = fmt.Sprintf(`[Unit]
Description=Quartz Sudo WebAuthn Approval Web UI (Go)
After=quartz-sudo-broker.service network-online.target
Requires=quartz-sudo-broker.service

[Service]
Type=simple
User=%s
Group=%s
ExecStart=%s sudo web --config %s --notify-config %s
RuntimeDirectory=quartz-sudo-web
RuntimeDirectoryMode=0700
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadOnlyPaths=/etc/quartz-sudo
CapabilityBoundingSet=
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
Restart=on-failure
RestartSec=2s

[Install]
WantedBy=multi-user.target
`, o.WebUser, o.WebGroup, o.BinaryPath, o.ConfigFile, o.NotifyFile)
	return units
}
