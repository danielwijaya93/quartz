package cli

import (
	"fmt"
	"io"
	"strings"

	quartz "github.com/danielwijaya93/quartz"
)

type embeddedDoc struct {
	Topic string
	Path  string
	Desc  string
}

var embeddedDocCatalog = []embeddedDoc{
	{Topic: "README", Path: "README.md", Desc: "Overview, CLI, TUI, auth, MCP, and mobile sudo"},
	{Topic: "CHANNEL_MAINTENANCE", Path: "docs/CHANNEL_MAINTENANCE.md", Desc: "Email channel & Stalwart JMAP operations/diagnostics"},
	{Topic: "STALWART_SETUP", Path: "docs/STALWART_SETUP.md", Desc: "Stalwart mail server setup and account provisioning"},
	{Topic: "SECURITY_MODEL", Path: "docs/SECURITY_MODEL.md", Desc: "Quartz security model and threat boundaries"},
}

func runDocsCmd(args []string, stdout, stderr io.Writer) int {
	if len(args) == 0 || args[0] == "list" || args[0] == "-l" || args[0] == "--list" {
		fmt.Fprintln(stdout, "Embedded Quartz docs (run `quartz docs <topic>` or `quartz docs search <query>`):")
		for _, d := range embeddedDocCatalog {
			data, _ := quartz.EmbeddedDocs.ReadFile(d.Path)
			fmt.Fprintf(stdout, "  %-22s (%4.1f KB)  %s\n", d.Topic, float64(len(data))/1024.0, d.Desc)
		}
		return 0
	}
	if args[0] == "-h" || args[0] == "--help" {
		fmt.Fprintln(stderr, `Usage: quartz docs [list | <topic> | search <query>]

Actions:
  list              List embedded documentation topics (default)
  <topic>           Print an embedded doc (e.g. README, CHANNEL_MAINTENANCE, STALWART_SETUP, SECURITY_MODEL)
  search <query>    Search across all embedded docs (case-insensitive)`)
		return 0
	}
	if args[0] == "search" || args[0] == "--search" {
		if len(args) < 2 {
			fmt.Fprintln(stderr, "Usage: quartz docs search <query>")
			return 2
		}
		query := strings.ToLower(strings.TrimSpace(strings.Join(args[1:], " ")))
		hits := 0
		for _, d := range embeddedDocCatalog {
			data, err := quartz.EmbeddedDocs.ReadFile(d.Path)
			if err != nil {
				continue
			}
			for idx, line := range strings.Split(string(data), "\n") {
				if strings.Contains(strings.ToLower(line), query) {
					fmt.Fprintf(stdout, "%s:%d: %s\n", d.Topic, idx+1, strings.TrimSpace(line))
					hits++
				}
			}
		}
		if hits == 0 {
			fmt.Fprintf(stdout, "No matches for %q in embedded docs.\n", query)
		}
		return 0
	}

	want := strings.ToLower(strings.TrimSpace(args[0]))
	want = strings.TrimPrefix(want, "docs/")
	want = strings.TrimSuffix(want, ".md")
	for _, d := range embeddedDocCatalog {
		if strings.ToLower(d.Topic) == want || strings.HasPrefix(strings.ToLower(d.Topic), want) {
			data, err := quartz.EmbeddedDocs.ReadFile(d.Path)
			if err != nil {
				fmt.Fprintf(stderr, "Error reading embedded doc %s: %v\n", d.Topic, err)
				return 1
			}
			_, _ = stdout.Write(data)
			if len(data) > 0 && data[len(data)-1] != '\n' {
				fmt.Fprintln(stdout)
			}
			return 0
		}
	}

	fmt.Fprintf(stderr, "Unknown doc topic %q. Run `quartz docs list` to see available topics.\n", args[0])
	return 1
}
