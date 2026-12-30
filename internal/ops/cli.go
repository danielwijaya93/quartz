package ops

import (
	"context"
	"flag"
	"fmt"
	"io"
	"sort"
	"strings"
)

type stringSliceFlag []string

func (s *stringSliceFlag) String() string {
	return strings.Join(*s, ",")
}

func (s *stringSliceFlag) Set(v string) error {
	*s = append(*s, v)
	return nil
}

// RunChannelOps dispatches channel operational subcommands ("doctor", "systemd").
func RunChannelOps(subcmd string, args []string, stdout, stderr io.Writer) int {
	switch strings.ToLower(strings.TrimSpace(subcmd)) {
	case "doctor":
		fs := flag.NewFlagSet("channel doctor", flag.ContinueOnError)
		fs.SetOutput(stderr)
		var opts ChannelDoctorOptions
		fs.StringVar(&opts.Transport, "transport", "", "Transport: jmap or mailbox-proxy")
		fs.StringVar(&opts.Inbox, "inbox", "", "Mailbox address")
		fs.StringVar(&opts.JMAPURL, "jmap-url", "", "JMAP server base URL")
		fs.StringVar(&opts.JMAPUsername, "jmap-username", "", "JMAP username")
		fs.StringVar(&opts.PasswordFile, "password-file", "", "Path to JMAP password file")
		fs.StringVar(&opts.ProxySocket, "proxy-socket", "", "Path to mailbox-proxy Unix socket")
		fs.StringVar(&opts.StateDB, "state-db", "", "Path to channel state.db")
		fs.BoolVar(&opts.VerifyTLS, "verify-tls", true, "Verify TLS certificates for JMAP")
		if err := fs.Parse(args); err != nil {
			return 2
		}
		return ChannelDoctor(context.Background(), opts, stdout)

	case "systemd":
		fs := flag.NewFlagSet("channel systemd", flag.ContinueOnError)
		fs.SetOutput(stderr)
		kind := "channel-email"
		var opts UnitOpts
		var allows stringSliceFlag
		fs.StringVar(&kind, "kind", kind, "Unit kind: channel-email or channel-proxy")
		fs.StringVar(&opts.BinaryPath, "binary", "/usr/local/bin/quartz-go", "Path to quartz-go binary")
		fs.StringVar(&opts.Name, "name", "email", "Proxy/channel instance name")
		fs.StringVar(&opts.User, "user", "", "Service user")
		fs.StringVar(&opts.Group, "group", "", "Service/socket group")
		fs.StringVar(&opts.Inbox, "inbox", "", "Mailbox address")
		fs.StringVar(&opts.JMAPURL, "jmap-url", "", "JMAP server URL")
		fs.StringVar(&opts.PasswordFile, "password-file", "", "Path to JMAP password file")
		fs.StringVar(&opts.StateDB, "state-db", "", "Path to state.db")
		fs.StringVar(&opts.ProxySocket, "proxy-socket", "", "Path to mailbox proxy socket")
		fs.Var(&allows, "allow", "Allowed sender email (repeatable)")
		fs.BoolVar(&opts.WithSocket, "socket", false, "Include systemd .socket unit")
		fs.BoolVar(&opts.ACPDirect, "acp-direct", false, "Forward email channel directly to an ACP agent (required for quartz-go)")
		if err := fs.Parse(args); err != nil {
			return 2
		}
		opts.AllowSenders = allows
		units, err := GenerateSystemdUnits(kind, opts)
		if err != nil {
			fmt.Fprintf(stderr, "error: %v\n", err)
			return 1
		}
		writeUnits(stdout, units)
		return 0

	default:
		fmt.Fprintf(stderr, "unknown channel ops subcommand %q (expected doctor or systemd)\n", subcmd)
		return 2
	}
}

// RunSudoOps dispatches sudo operational subcommands ("doctor", "restart", "systemd").
func RunSudoOps(subcmd string, args []string, stdout, stderr io.Writer) int {
	switch strings.ToLower(strings.TrimSpace(subcmd)) {
	case "restart":
		return SudoRestart(stdout, stderr)

	case "doctor":
		fs := flag.NewFlagSet("sudo doctor", flag.ContinueOnError)
		fs.SetOutput(stderr)
		var opts SudoDoctorOptions
		fs.StringVar(&opts.ConfigFile, "config", "", "Path to /etc/quartz-sudo/config.json")
		fs.StringVar(&opts.CredentialsFile, "credentials", "", "Path to /etc/quartz-sudo/credentials.json")
		fs.StringVar(&opts.ReqSock, "req-sock", "", "Path to req.sock")
		fs.StringVar(&opts.CtrlSock, "ctrl-sock", "", "Path to ctrl.sock")
		if err := fs.Parse(args); err != nil {
			return 2
		}
		return SudoDoctor(opts, stdout)

	case "systemd":
		fs := flag.NewFlagSet("sudo systemd", flag.ContinueOnError)
		fs.SetOutput(stderr)
		kind := "sudo-broker"
		var opts UnitOpts
		fs.StringVar(&kind, "kind", kind, "Unit kind: sudo-broker or sudo-web")
		fs.StringVar(&opts.BinaryPath, "binary", "/usr/local/bin/quartz-go", "Path to quartz-go binary")
		fs.StringVar(&opts.Group, "group", "", "Group allowed to access req.sock")
		fs.StringVar(&opts.WebUser, "web-user", "sudobroker", "Unprivileged user for sudo-web")
		fs.StringVar(&opts.WebGroup, "web-group", "", "Group for sudo-web and ctrl.sock")
		fs.StringVar(&opts.ConfigFile, "config", "", "Path to config.json")
		fs.StringVar(&opts.NotifyFile, "notify-config", "", "Path to notify.json")
		fs.StringVar(&opts.IdleTimeout, "idle-timeout", "60s", "Idle timeout for socket-activated daemons")
		fs.BoolVar(&opts.WithSocket, "socket", false, "Include systemd .socket units")
		if err := fs.Parse(args); err != nil {
			return 2
		}
		units, err := GenerateSystemdUnits(kind, opts)
		if err != nil {
			fmt.Fprintf(stderr, "error: %v\n", err)
			return 1
		}
		writeUnits(stdout, units)
		return 0

	default:
		fmt.Fprintf(stderr, "unknown sudo ops subcommand %q (expected doctor, restart, or systemd)\n", subcmd)
		return 2
	}
}

func writeUnits(out io.Writer, units map[string]string) {
	if out == nil {
		return
	}
	names := make([]string, 0, len(units))
	for k := range units {
		names = append(names, k)
	}
	sort.Strings(names)
	for i, name := range names {
		if i > 0 {
			fmt.Fprintln(out)
		}
		fmt.Fprintf(out, "# %s\n%s", name, units[name])
	}
}
