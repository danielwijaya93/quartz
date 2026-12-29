package main

import (
	"fmt"
	"os"

	"github.com/danielwijaya93/quartz/internal/channels"
	"github.com/danielwijaya93/quartz/internal/mailboxproxy"
	"github.com/danielwijaya93/quartz/internal/sudo"
)

const version = "2.0.0-phase4a"

func usage() {
	fmt.Fprintf(os.Stderr, `quartz %s (Go)

Usage:
  quartz channel <email|send|status|mailbox-proxy> [options]
  quartz sudo <broker|web|req|status> [options]
  quartz --version
`, version)
}

func main() {
	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	switch os.Args[1] {
	case "-v", "--version", "version":
		fmt.Println(version)
	case "-h", "--help", "help":
		usage()
	case "channel":
		if len(os.Args) < 3 {
			usage()
			os.Exit(2)
		}
		switch os.Args[2] {
		case "mailbox-proxy":
			os.Exit(mailboxproxy.RunCLI(os.Args[3:]))
		default:
			os.Exit(channels.RunCLI(os.Args[2:], buildChannelDeps()))
		}
	case "sudo":
		os.Exit(sudo.RunCLI(os.Args[2:]))
	default:
		fmt.Fprintf(os.Stderr, "unknown command: %s\n", os.Args[1])
		usage()
		os.Exit(2)
	}
}
