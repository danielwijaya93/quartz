package mailboxproxy

import (
	"flag"
	"fmt"
	"os"
	"os/signal"
	"sort"
	"strconv"
	"strings"
	"syscall"

	"github.com/danielwijaya93/quartz/internal/jmap"
)

type intSliceFlag []int

func (f *intSliceFlag) String() string {
	parts := make([]string, len(*f))
	for i, v := range *f {
		parts[i] = strconv.Itoa(v)
	}
	return strings.Join(parts, ",")
}

func (f *intSliceFlag) Set(s string) error {
	v, err := strconv.Atoi(strings.TrimSpace(s))
	if err != nil {
		return fmt.Errorf("invalid uid %q: %w", s, err)
	}
	*f = append(*f, v)
	return nil
}

// CLIConfig holds parsed flags for `quartz channel mailbox-proxy`.
type CLIConfig struct {
	SocketPath   string
	Inbox        string
	JmapURL      string
	JmapUsername string
	PasswordFile string
	AllowedUIDs  []int
}

func parseCLIFlags(args []string) (CLIConfig, error) {
	fs := flag.NewFlagSet("mailbox-proxy", flag.ContinueOnError)
	fs.SetOutput(os.Stderr)

	var cfg CLIConfig
	var allowed intSliceFlag

	fs.StringVar(&cfg.SocketPath, "socket", "", "Unix socket path to listen on (required).")
	fs.StringVar(&cfg.Inbox, "inbox", "", "Mailbox address served by this proxy (required).")
	fs.StringVar(&cfg.JmapURL, "jmap-url", os.Getenv("QUARTZ_JMAP_URL"), "JMAP server base URL (or QUARTZ_JMAP_URL).")
	fs.StringVar(&cfg.JmapUsername, "jmap-username", os.Getenv("QUARTZ_JMAP_USERNAME"), "JMAP login username (defaults to --inbox).")
	fs.StringVar(&cfg.PasswordFile, "password-file", jmap.DefaultPasswordFile(), "Path to file containing JMAP password.")
	fs.Var(&allowed, "allowed-uid", "Worker UID allowed to connect (repeatable; default: current UID).")

	if err := fs.Parse(args); err != nil {
		return cfg, err
	}

	cfg.SocketPath = strings.TrimSpace(cfg.SocketPath)
	cfg.Inbox = strings.TrimSpace(cfg.Inbox)
	cfg.JmapURL = strings.TrimSpace(cfg.JmapURL)
	cfg.JmapUsername = strings.TrimSpace(cfg.JmapUsername)
	cfg.PasswordFile = strings.TrimSpace(cfg.PasswordFile)

	if cfg.SocketPath == "" {
		return cfg, fmt.Errorf("--socket is required for mailbox-proxy")
	}
	if cfg.Inbox == "" {
		return cfg, fmt.Errorf("--inbox is required for mailbox-proxy")
	}
	if cfg.JmapURL == "" {
		return cfg, fmt.Errorf("--jmap-url is required for mailbox-proxy (or set QUARTZ_JMAP_URL)")
	}
	if cfg.JmapUsername == "" {
		cfg.JmapUsername = cfg.Inbox
	}
	if len(allowed) == 0 {
		cfg.AllowedUIDs = []int{os.Getuid()}
	} else {
		seen := make(map[int]bool, len(allowed))
		for _, u := range allowed {
			if !seen[u] {
				seen[u] = true
				cfg.AllowedUIDs = append(cfg.AllowedUIDs, u)
			}
		}
		sort.Ints(cfg.AllowedUIDs)
	}
	return cfg, nil
}

// RunCLI runs the `quartz channel mailbox-proxy <args...>` command and returns an exit code.
func RunCLI(args []string) int {
	cfg, err := parseCLIFlags(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		return 2
	}

	password, err := jmap.LoadPassword("", cfg.PasswordFile)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		return 1
	}

	adapter := jmap.New(jmap.Config{
		ServerURL:   cfg.JmapURL,
		Username:    cfg.JmapUsername,
		Password:    password,
		SelfAddress: cfg.Inbox,
		VerifyTLS:   true,
	})
	server := NewServer(adapter, cfg.SocketPath, cfg.AllowedUIDs)
	if err := server.Start(); err != nil {
		fmt.Fprintf(os.Stderr, "error: failed to start mailbox proxy: %v\n", err)
		_ = adapter.Close()
		return 1
	}

	fmt.Fprintf(os.Stderr, "quartz mailbox-proxy listening on %s for %s (allowed_uids=%v)\n",
		cfg.SocketPath, cfg.Inbox, cfg.AllowedUIDs)

	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	<-sigCh
	signal.Stop(sigCh)

	_ = server.Close()
	return 0
}
