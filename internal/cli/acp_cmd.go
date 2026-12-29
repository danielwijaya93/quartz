package cli

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"strings"
	"time"

	"github.com/danielwijaya93/quartz/internal/acp"
)

func runACPCmd(args []string, stdout, stderr io.Writer) int {
	if len(args) == 0 || args[0] == "-h" || args[0] == "--help" {
		fmt.Fprintln(stderr, `Usage: quartz acp <action> [options]

Actions:
  doctor [--cwd <dir>] [--json]   Check the ACP agent binary, initialize it, and probe a session`)
		if len(args) == 0 {
			return 2
		}
		return 0
	}
	if args[0] != "doctor" {
		fmt.Fprintf(stderr, "Error: unknown acp action %q (expected doctor)\n", args[0])
		return 2
	}

	cwd, _ := os.Getwd()
	asJSON := false
	rest := args[1:]
	for i := 0; i < len(rest); i++ {
		a := rest[i]
		switch {
		case a == "--json":
			asJSON = true
		case a == "--cwd":
			if i+1 >= len(rest) {
				fmt.Fprintln(stderr, "Error: --cwd requires a directory")
				return 2
			}
			cwd = rest[i+1]
			i++
		case strings.HasPrefix(a, "--cwd="):
			cwd = strings.TrimPrefix(a, "--cwd=")
		default:
			fmt.Fprintf(stderr, "Error: unknown flag %q for quartz acp doctor\n", a)
			return 2
		}
	}

	cfg := acp.LoadConfig("")
	mgr := acp.NewManager(cwd, &cfg)
	defer mgr.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	report := mgr.Doctor(ctx)

	if asJSON {
		b, _ := json.MarshalIndent(report, "", "  ")
		fmt.Fprintln(stdout, string(b))
	} else if report.Found && report.Error == "" {
		name := report.AgentName
		if name == "" {
			name = "unknown"
		}
		fmt.Fprintf(stdout, "ACP agent found: %s (%s %s)\n", report.Command, name, report.AgentVersion)
		fmt.Fprintf(stdout, "Models: %s\n", joinOrNone(report.Models))
		fmt.Fprintf(stdout, "Modes: %s\n", joinOrNone(report.Modes))
		fmt.Fprintf(stdout, "Thought levels: %s\n", joinOrNone(report.ThoughtLevels))
		fmt.Fprintf(stdout, "Auth methods: %s\n", joinOrNone(report.AuthMethodIDs))
	} else {
		errMsg := report.Error
		if errMsg == "" {
			errMsg = "not found"
		}
		fmt.Fprintf(stderr, "ACP doctor failed for %s: %s\n", report.Command, errMsg)
		fmt.Fprintln(stderr, "Install the agent CLI (or fix `command` in ~/.quartz/acp.json), then run `agy acp --login` once in a terminal.")
	}

	if !report.Found || report.Error != "" {
		return 1
	}
	return 0
}

func joinOrNone(items []string) string {
	if len(items) == 0 {
		return "(none reported)"
	}
	return strings.Join(items, ", ")
}
