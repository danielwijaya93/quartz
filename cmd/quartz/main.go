package main

import (
	"fmt"
	"os"
	"strings"

	_ "golang.org/x/crypto/x509roots/fallback"

	"github.com/danielwijaya93/quartz/internal/channels"
	"github.com/danielwijaya93/quartz/internal/cli"
	"github.com/danielwijaya93/quartz/internal/mailboxproxy"
	"github.com/danielwijaya93/quartz/internal/ops"
	"github.com/danielwijaya93/quartz/internal/sudo"
)

var version = "2.0.2"

func usage() {
	fmt.Fprintf(os.Stderr, `quartz %s (Go) — minimal coding agent with a stateless Python execution tool.

Usage:
  quartz [options]
  quartz -p "<prompt>" [options]
  quartz <subcommand> [args...]

Options:
  -h, --help                 Show this help message and exit
  -V, -v, --version          Show version and exit
  -p, --prompt <text>        Run a single prompt in headless mode and exit (use '-' for stdin)
  --image, --attach <path>   Attach an image file to the -p prompt (repeatable)
  --cwd <dir>                Working directory for the agent (default: current directory)
  -c, --continue             Resume the most recent session (prefers current directory)
  -r, --resume <id-or-name>  Resume a specific session by ID, unique prefix, or name
  --fork                     Fork the resumed session (-r or -c) into a new session ID
  --provider <name>          LLM provider override (default: from config / auto)
  --model <id>               Model ID override
  --effort <level>           Reasoning effort override (low|medium|high|xhigh|max)
  --verbose                  Always show full code and output panels
  --no-meter                 Disable the per-turn [harness] status meter
  --progress-every <N>       Ask the model to update the user every N tool calls (0 disables)
  --json                     Headless: emit JSON {session_id, text, usage}
  --acp                      Headless: route turn through external ACP agent
  --max-turns <N>            Headless: maximum number of LLM turns

Subcommands:
  quartz auth <list|status|set|login|delete|logout>                     Manage provider API keys
  quartz config <show|get <key>|set <key> <value>>                      View/update settings
  quartz sessions [list|show <id>|delete <id>]                          Manage saved sessions
  quartz mcp <list|show|add|remove|enable|disable|logout>               Manage MCP servers (~/.quartz/mcp.json)
  quartz acp doctor [--cwd <dir>] [--json]                              Check external ACP agent health
  quartz docs [list|<topic>|search <query>]                             Read embedded Quartz documentation
  quartz channel <email|send|status|mailbox-proxy|doctor|systemd>       Email channel gateway & proxies
  quartz sudo <broker|web|req|status|doctor|restart|systemd>            Biometric mobile sudo approval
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
	case "sessions", "auth", "config", "mcp", "acp", "docs":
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
		if len(args) >= 2 && (args[1] == "doctor" || args[1] == "restart" || args[1] == "systemd") {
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
