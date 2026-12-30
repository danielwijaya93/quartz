package main

import (
	"fmt"
	"os"

	_ "golang.org/x/crypto/x509roots/fallback"

	"github.com/danielwijaya93/quartz/internal/channels"
	"github.com/danielwijaya93/quartz/internal/mailboxproxy"
	"github.com/danielwijaya93/quartz/internal/ops"
	"github.com/danielwijaya93/quartz/internal/sudo"
)

var version = "2.1.0-daemons"

func usage() {
	fmt.Fprintf(os.Stderr, `quartz-go %s — lightweight Go companion daemons for Quartz.

Usage:
  quartz-go <subcommand> [args...]

Subcommands:
  quartz-go channel mailbox-proxy [flags]       Scoped JMAP mailbox proxy daemon
  quartz-go channel email --acp-direct [flags]  Email gateway forwarding directly to ACP (e.g. agy acp)
  quartz-go channel <send|status|doctor|systemd>
  quartz-go sudo <broker|web|req|status|doctor|restart|systemd>
                                                Biometric mobile sudo approval daemons & CLI

Note: For the interactive Quartz coding agent / TUI, use the Python 'quartz' CLI (quartz-agent).
`, version)
}

func main() {
	args := os.Args[1:]
	if len(args) == 0 {
		usage()
		os.Exit(2)
	}

	switch args[0] {
	case "-v", "-V", "--version", "version":
		fmt.Println(version)
	case "-h", "--help", "help":
		usage()
	case "channel":
		if len(args) < 2 {
			usage()
			os.Exit(2)
		}
		switch args[1] {
		case "mailbox-proxy":
			os.Exit(mailboxproxy.RunCLI(args[2:]))
		case "doctor", "systemd":
			os.Exit(ops.RunChannelOps(args[1], args[2:], os.Stdout, os.Stderr))
		default:
			os.Exit(channels.RunCLI(args[1:], buildChannelDeps()))
		}
	case "sudo":
		if len(args) >= 2 && (args[1] == "doctor" || args[1] == "restart" || args[1] == "systemd") {
			os.Exit(ops.RunSudoOps(args[1], args[2:], os.Stdout, os.Stderr))
		}
		os.Exit(sudo.RunCLI(args[1:]))
	default:
		fmt.Fprintf(os.Stderr, "unknown command: %s\n", args[0])
		usage()
		os.Exit(2)
	}
}
