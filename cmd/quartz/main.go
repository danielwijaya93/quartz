package main

import (
	"fmt"
	"os"
	"strings"

	"github.com/danielwijaya93/quartz/internal/channels"
	"github.com/danielwijaya93/quartz/internal/cli"
	"github.com/danielwijaya93/quartz/internal/mailboxproxy"
	"github.com/danielwijaya93/quartz/internal/ops"
	"github.com/danielwijaya93/quartz/internal/sudo"
)

var version = "2.0.2"

func usage() {
	fmt.Fprintf(os.Stderr, `quartz %s (Go)

Usage:
  quartz [--resume <id>] [--provider <p>] [--model <m>] [--effort <e>]  Launch interactive TUI
  quartz -p "<prompt>" [--resume <id>] [--json] [--acp]                 Run headless prompt
  quartz mcp <list|show|add|remove|enable|disable|logout>               Manage MCP servers
  quartz acp doctor [--cwd <dir>] [--json]                              Check external ACP agent
  quartz sessions [list|show <id>|delete <id>]                          Manage saved sessions
  quartz auth <list|status|set|login|delete|logout>                     Manage provider credentials
  quartz config <show|get <key>|set <key> <value>>                      View/update settings
  quartz channel <email|send|status|mailbox-proxy|doctor|systemd>       Email channel & proxies
  quartz sudo <broker|web|req|status|doctor|systemd>                    Biometric sudo broker
  quartz --version | -V
`, version)
}

func hasPromptFlag(args []string) bool {
	for _, a := range args {
		if a == "-p" || a == "--prompt" || strings.HasPrefix(a, "-p=") || strings.HasPrefix(a, "--prompt=") {
			return true
		}
	}
	return false
}

func main() {
	args := os.Args[1:]
	if len(args) == 0 {
		os.Exit(runInteractiveTUI(nil))
	}

	switch args[0] {
	case "-v", "-V", "--version", "version":
		fmt.Println(version)
	case "-h", "--help", "help":
		usage()
	case "sessions", "auth", "config", "mcp", "acp":
		os.Exit(cli.RunSubcommand(args[0], args[1:], os.Stdout, os.Stderr))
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
		if len(args) >= 2 && (args[1] == "doctor" || args[1] == "systemd") {
			os.Exit(ops.RunSudoOps(args[1], args[2:], os.Stdout, os.Stderr))
		}
		os.Exit(sudo.RunCLI(args[1:]))
	default:
		if hasPromptFlag(args) {
			os.Exit(cli.RunHeadless(args, os.Stdout, os.Stderr, os.Stdin))
		}
		if strings.HasPrefix(args[0], "-") {
			os.Exit(runInteractiveTUI(args))
		}
		fmt.Fprintf(os.Stderr, "unknown command: %s\n", args[0])
		usage()
		os.Exit(2)
	}
}
