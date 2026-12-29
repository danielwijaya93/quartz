package sudo

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"syscall"
	"time"
)

// RunCLI dispatches `quartz sudo <broker|web|req|status> ...`.
// Returns the process exit code.
func RunCLI(args []string) int {
	if len(args) == 0 {
		fmt.Fprintln(os.Stderr, "Usage: quartz sudo <broker|web|req|status> [options]")
		return 2
	}
	sub := args[0]
	rest := args[1:]

	switch sub {
	case "broker":
		fs := flag.NewFlagSet("quartz sudo broker", flag.ContinueOnError)
		cfgPath := fs.String("config", DefaultConfigFile, "Path to config.json")
		idleTimeout := fs.Duration("idle-timeout", 0, "Exit cleanly after idle duration with no pending requests (e.g. 60s)")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		cfg, err := LoadBrokerConfig(*cfgPath)
		if err != nil {
			log.Printf("Failed to load broker config %s: %v", *cfgPath, err)
			return 1
		}
		ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
		defer stop()
		if err := ServeBroker(ctx, cfg, *idleTimeout); err != nil {
			log.Printf("Broker error: %v", err)
			return 1
		}
		return 0

	case "web":
		fs := flag.NewFlagSet("quartz sudo web", flag.ContinueOnError)
		cfgPath := fs.String("config", DefaultConfigFile, "Path to config.json")
		notifyPath := fs.String("notify-config", DefaultNotifyFile, "Path to notify.json")
		tcpBind := fs.String("tcp", "", "Optional host:port for local testing instead of Unix socket")
		idleTimeout := fs.Duration("idle-timeout", 0, "Exit cleanly after idle duration with no pending requests (e.g. 60s)")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		ctrlSock := DefaultCtrlSock
		webSock := DefaultWebSock
		if raw, err := os.ReadFile(*cfgPath); err == nil {
			var m map[string]any
			if json.Unmarshal(raw, &m) == nil {
				if s, ok := m["ctrl_sock"].(string); ok && s != "" {
					ctrlSock = s
				}
				if s, ok := m["web_sock"].(string); ok && s != "" {
					webSock = s
				}
			}
		}
		ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
		defer stop()
		err := ServeWeb(ctx, WebOptions{
			CtrlSock:    ctrlSock,
			WebSock:     webSock,
			TCPBind:     *tcpBind,
			NotifyFile:  *notifyPath,
			IdleTimeout: *idleTimeout,
		})
		if err != nil {
			log.Printf("Web server error: %v", err)
			return 1
		}
		return 0

	case "req":
		fs := flag.NewFlagSet("quartz sudo req", flag.ContinueOnError)
		reason := fs.String("reason", "", "Human-readable reason shown on the approval page")
		asyncMode := fs.Bool("async", false, "Return immediately with request_id")
		asJSON := fs.Bool("json", false, "Print raw JSON result")
		sockPath := fs.String("sock", DefaultReqSock, "Path to broker req.sock")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		if *reason == "" {
			fmt.Fprintln(os.Stderr, "Error: --reason is required")
			return 2
		}
		cmd := fs.Args()
		if len(cmd) > 0 && cmd[0] == "--" {
			cmd = cmd[1:]
		}
		if len(cmd) == 0 {
			fmt.Fprintln(os.Stderr, "Error: command is required (e.g. quartz sudo req --reason '...' -- /usr/bin/id)")
			return 2
		}
		timeout := 420 * time.Second
		if *asyncMode {
			timeout = 15 * time.Second
		}
		res, err := IPCCall(*sockPath, map[string]any{
			"action": "request",
			"reason": *reason,
			"argv":   cmd,
			"wait":   !*asyncMode,
		}, timeout)
		if err != nil {
			fmt.Fprintf(os.Stderr, "Error connecting to %s: %v\nRun `quartz sudo doctor` to check the broker.\n", *sockPath, err)
			return 1
		}
		if *asJSON {
			b, _ := json.MarshalIndent(res, "", "  ")
			fmt.Println(string(b))
			if ok, _ := res["ok"].(bool); ok {
				return 0
			}
			if ec, ok := asInt(res["exit_code"]); ok && ec != 0 {
				return ec
			}
			return 1
		}
		if *asyncMode {
			if ok, _ := res["ok"].(bool); !ok {
				fmt.Fprintf(os.Stderr, "Error: %v\n", res["error"])
				return 1
			}
			u, _ := res["url"].(string)
			fmt.Printf("pending %v %s\n", res["request_id"], u)
			return 0
		}
		if out, ok := res["stdout"].(string); ok && out != "" {
			fmt.Print(out)
		}
		if errOut, ok := res["stderr"].(string); ok && errOut != "" {
			fmt.Fprint(os.Stderr, errOut)
		}
		if ok, _ := res["ok"].(bool); !ok {
			if e, ok := res["error"].(string); ok && e != "" {
				fmt.Fprintf(os.Stderr, "Error: %s\n", e)
			}
			if ec, ok := asInt(res["exit_code"]); ok && ec != 0 {
				return ec
			}
			return 1
		}
		if ec, ok := asInt(res["exit_code"]); ok {
			return ec
		}
		return 0

	case "status":
		fs := flag.NewFlagSet("quartz sudo status", flag.ContinueOnError)
		sockPath := fs.String("sock", DefaultReqSock, "Path to broker req.sock")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		if fs.NArg() != 1 {
			fmt.Fprintln(os.Stderr, "Usage: quartz sudo status <request_id>")
			return 2
		}
		reqID := fs.Arg(0)
		res, err := IPCCall(*sockPath, map[string]any{"action": "status", "request_id": reqID}, 15*time.Second)
		if err != nil {
			fmt.Fprintf(os.Stderr, "Error connecting to %s: %v\nRun `quartz sudo doctor` to check the broker.\n", *sockPath, err)
			return 1
		}
		b, _ := json.MarshalIndent(res, "", "  ")
		fmt.Println(string(b))
		if ok, _ := res["ok"].(bool); ok {
			return 0
		}
		return 1

	default:
		fmt.Fprintf(os.Stderr, "Unknown quartz sudo subcommand: %q\nUsage: quartz sudo <broker|web|req|status> [options]\n", sub)
		return 2
	}
}
