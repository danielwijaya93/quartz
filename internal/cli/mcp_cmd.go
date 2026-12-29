package cli

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

func defaultMCPConfigPath() string {
	if override := strings.TrimSpace(os.Getenv("QUARTZ_MCP_CONFIG")); override != "" {
		return override
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return filepath.Join(".quartz", "mcp.json")
	}
	return filepath.Join(home, ".quartz", "mcp.json")
}

func defaultMCPAuthPath() string {
	if override := strings.TrimSpace(os.Getenv("QUARTZ_MCP_AUTH")); override != "" {
		return override
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return filepath.Join(".quartz", "mcp_auth.json")
	}
	return filepath.Join(home, ".quartz", "mcp_auth.json")
}

func readMCPDoc(path string) (map[string]any, map[string]map[string]any, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return map[string]any{}, map[string]map[string]any{}, nil
		}
		return nil, nil, err
	}
	if strings.TrimSpace(string(data)) == "" {
		return map[string]any{}, map[string]map[string]any{}, nil
	}
	var root map[string]any
	if err := json.Unmarshal(data, &root); err != nil {
		return nil, nil, err
	}
	if root == nil {
		root = map[string]any{}
	}
	servers := map[string]map[string]any{}
	if rawServers, ok := root["mcpServers"].(map[string]any); ok {
		for k, v := range rawServers {
			if m, ok := v.(map[string]any); ok {
				servers[k] = m
			}
		}
	}
	return root, servers, nil
}

func writeMCPDoc(path string, root map[string]any, servers map[string]map[string]any) error {
	if root == nil {
		root = map[string]any{}
	}
	root["mcpServers"] = servers
	return writeConfigMap(path, root)
}

func parseKVPairs(items []string, flagName string) (map[string]string, error) {
	out := make(map[string]string, len(items))
	for _, item := range items {
		k, v, ok := strings.Cut(item, "=")
		if !ok || strings.TrimSpace(k) == "" {
			return nil, fmt.Errorf("%s expects KEY=VALUE, got %q", flagName, item)
		}
		out[strings.TrimSpace(k)] = v
	}
	return out, nil
}

func mcpServerEnabled(spec map[string]any) bool {
	if v, ok := spec["disabled"].(bool); ok && v {
		return false
	}
	if v, ok := spec["enabled"].(bool); ok && !v {
		return false
	}
	return true
}

func runMCPCmd(args []string, stdout, stderr io.Writer, cfgPath string) int {
	if strings.TrimSpace(cfgPath) == "" {
		cfgPath = defaultMCPConfigPath()
	}
	if len(args) == 0 || args[0] == "-h" || args[0] == "--help" {
		fmt.Fprintln(stderr, `Usage: quartz mcp <action> [options]

Actions:
  list [--json]                                                List configured MCP servers
  show <name> [--raw]                                          Show a server's configuration
  add <name> --url <url> [--header K=V]... [--disabled]        Add or update an HTTP MCP server
  add <name> [--env K=V]... [--cwd <dir>] [--disabled] -- cmd  Add or update a stdio MCP server
  remove <name>                                                Remove an MCP server
  enable <name...| --all>                                      Enable one or more MCP servers
  disable <name...| --all>                                     Disable one or more MCP servers
  logout <name>                                                Remove stored OAuth tokens`)
		if len(args) == 0 {
			return 2
		}
		return 0
	}

	action := args[0]
	rest := args[1:]

	switch action {
	case "list":
		asJSON := false
		for _, a := range rest {
			if a == "--json" {
				asJSON = true
			}
		}
		_, servers, err := readMCPDoc(cfgPath)
		if err != nil {
			fmt.Fprintf(stderr, "Error: read %s: %v\n", cfgPath, err)
			return 1
		}
		if asJSON {
			b, _ := json.MarshalIndent(servers, "", "  ")
			fmt.Fprintln(stdout, string(b))
			return 0
		}
		if len(servers) == 0 {
			fmt.Fprintf(stdout, "No MCP servers configured in %s\n", cfgPath)
			fmt.Fprintln(stdout, "Add one with `quartz mcp add <name> --url <url>` or `quartz mcp add <name> -- <command> args...`.")
			return 0
		}
		names := make([]string, 0, len(servers))
		for n := range servers {
			names = append(names, n)
		}
		sort.Strings(names)
		for _, name := range names {
			spec := servers[name]
			status := "enabled"
			if !mcpServerEnabled(spec) {
				status = "disabled"
			}
			var target string
			if u, ok := spec["url"].(string); ok && u != "" {
				target = "http: " + u
			} else {
				cmd, _ := spec["command"].(string)
				parts := []string{cmd}
				if rawArgs, ok := spec["args"].([]any); ok {
					for _, a := range rawArgs {
						parts = append(parts, fmt.Sprint(a))
					}
				}
				target = "stdio: " + strings.TrimSpace(strings.Join(parts, " "))
			}
			var extras []string
			if h, ok := spec["headers"].(map[string]any); ok && len(h) > 0 {
				extras = append(extras, "headers")
			} else if _, ok := spec["x-api-key"].(string); ok {
				extras = append(extras, "headers")
			}
			if e, ok := spec["env"].(map[string]any); ok && len(e) > 0 {
				extras = append(extras, "env")
			}
			extraStr := ""
			if len(extras) > 0 {
				extraStr = " (" + strings.Join(extras, ", ") + ")"
			}
			fmt.Fprintf(stdout, "  %s [%s] — %s%s\n", name, status, target, extraStr)
		}
		return 0

	case "show":
		var name string
		raw := false
		for _, a := range rest {
			if a == "--raw" {
				raw = true
			} else if name == "" && !strings.HasPrefix(a, "-") {
				name = a
			}
		}
		if name == "" {
			fmt.Fprintln(stderr, "Usage: quartz mcp show <name> [--raw]")
			return 2
		}
		_, servers, err := readMCPDoc(cfgPath)
		if err != nil {
			fmt.Fprintf(stderr, "Error: read %s: %v\n", cfgPath, err)
			return 1
		}
		spec, ok := servers[name]
		if !ok {
			fmt.Fprintf(stderr, "MCP server %q not found in %s\n", name, cfgPath)
			return 1
		}
		out := map[string]any{}
		for k, v := range spec {
			if !raw && (k == "headers" || k == "env") {
				if m, ok := v.(map[string]any); ok {
					redacted := make(map[string]string, len(m))
					for mk := range m {
						redacted[mk] = "<redacted>"
					}
					out[k] = redacted
					continue
				}
			}
			out[k] = v
		}
		enc := json.NewEncoder(stdout)
		enc.SetEscapeHTML(false)
		enc.SetIndent("", "  ")
		_ = enc.Encode(out)
		return 0

	case "add":
		var (
			name     string
			urlVal   string
			cwdVal   string
			disabled bool
			headers  []string
			envs     []string
			cmdParts []string
			afterDD  bool
		)
		for i := 0; i < len(rest); i++ {
			a := rest[i]
			if afterDD {
				cmdParts = append(cmdParts, a)
				continue
			}
			if a == "--" {
				afterDD = true
				continue
			}
			switch {
			case a == "--url":
				if i+1 >= len(rest) {
					fmt.Fprintln(stderr, "Error: --url requires a value")
					return 2
				}
				urlVal = rest[i+1]
				i++
			case strings.HasPrefix(a, "--url="):
				urlVal = strings.TrimPrefix(a, "--url=")
			case a == "--header":
				if i+1 >= len(rest) {
					fmt.Fprintln(stderr, "Error: --header requires KEY=VALUE")
					return 2
				}
				headers = append(headers, rest[i+1])
				i++
			case strings.HasPrefix(a, "--header="):
				headers = append(headers, strings.TrimPrefix(a, "--header="))
			case a == "--env":
				if i+1 >= len(rest) {
					fmt.Fprintln(stderr, "Error: --env requires KEY=VALUE")
					return 2
				}
				envs = append(envs, rest[i+1])
				i++
			case strings.HasPrefix(a, "--env="):
				envs = append(envs, strings.TrimPrefix(a, "--env="))
			case a == "--cwd":
				if i+1 >= len(rest) {
					fmt.Fprintln(stderr, "Error: --cwd requires a value")
					return 2
				}
				cwdVal = rest[i+1]
				i++
			case strings.HasPrefix(a, "--cwd="):
				cwdVal = strings.TrimPrefix(a, "--cwd=")
			case a == "--disabled":
				disabled = true
			case strings.HasPrefix(a, "-"):
				fmt.Fprintf(stderr, "Error: unknown flag %q for quartz mcp add\n", a)
				return 2
			default:
				if name == "" {
					name = strings.TrimSpace(a)
				} else {
					cmdParts = append(cmdParts, a)
				}
			}
		}
		if name == "" {
			fmt.Fprintln(stderr, "Usage: quartz mcp add <name> --url <url> | -- <command> [args...]")
			return 2
		}
		spec := map[string]any{}
		if urlVal != "" {
			spec["url"] = urlVal
			if len(headers) > 0 {
				hdrMap, err := parseKVPairs(headers, "--header")
				if err != nil {
					fmt.Fprintf(stderr, "Error: %v\n", err)
					return 2
				}
				spec["headers"] = hdrMap
			}
		} else {
			if len(cmdParts) == 0 {
				fmt.Fprintln(stderr, "Error: provide --url or a stdio command, e.g. `quartz mcp add <name> --url https://example.com/mcp` or `quartz mcp add <name> -- npx -y <package>`")
				return 2
			}
			spec["command"] = cmdParts[0]
			if len(cmdParts) > 1 {
				spec["args"] = cmdParts[1:]
			}
			if len(envs) > 0 {
				envMap, err := parseKVPairs(envs, "--env")
				if err != nil {
					fmt.Fprintf(stderr, "Error: %v\n", err)
					return 2
				}
				spec["env"] = envMap
			}
			if cwdVal != "" {
				spec["cwd"] = cwdVal
			}
		}
		if disabled {
			spec["enabled"] = false
		}
		root, servers, err := readMCPDoc(cfgPath)
		if err != nil {
			fmt.Fprintf(stderr, "Error: read %s: %v\n", cfgPath, err)
			return 1
		}
		servers[name] = spec
		if err := writeMCPDoc(cfgPath, root, servers); err != nil {
			fmt.Fprintf(stderr, "Error: write %s: %v\n", cfgPath, err)
			return 1
		}
		fmt.Fprintf(stdout, "Saved MCP server '%s' to %s\n", name, cfgPath)
		return 0

	case "remove", "rm":
		if len(rest) < 1 {
			fmt.Fprintln(stderr, "Usage: quartz mcp remove <name>")
			return 2
		}
		name := strings.TrimSpace(rest[0])
		root, servers, err := readMCPDoc(cfgPath)
		if err != nil {
			fmt.Fprintf(stderr, "Error: read %s: %v\n", cfgPath, err)
			return 1
		}
		if _, ok := servers[name]; !ok {
			fmt.Fprintf(stderr, "MCP server '%s' not found in %s. Run `quartz mcp list` to see configured names.\n", name, cfgPath)
			return 1
		}
		delete(servers, name)
		if err := writeMCPDoc(cfgPath, root, servers); err != nil {
			fmt.Fprintf(stderr, "Error: write %s: %v\n", cfgPath, err)
			return 1
		}
		fmt.Fprintf(stdout, "Removed MCP server '%s' from %s\n", name, cfgPath)
		return 0

	case "enable", "disable":
		targetEnabled := action == "enable"
		allFlag := false
		var targets []string
		for _, a := range rest {
			if a == "--all" {
				allFlag = true
			} else if strings.HasPrefix(a, "-") {
				fmt.Fprintf(stderr, "Error: unknown flag %q\n", a)
				return 2
			} else {
				targets = append(targets, a)
			}
		}
		root, servers, err := readMCPDoc(cfgPath)
		if err != nil {
			fmt.Fprintf(stderr, "Error: read %s: %v\n", cfgPath, err)
			return 1
		}
		if allFlag {
			targets = make([]string, 0, len(servers))
			for n := range servers {
				targets = append(targets, n)
			}
			sort.Strings(targets)
		}
		if len(targets) == 0 {
			fmt.Fprintf(stderr, "Error: specify server name(s) or --all (e.g. `quartz mcp %s <name>`)\n", action)
			return 2
		}
		var updated, missing []string
		for _, n := range targets {
			spec, ok := servers[n]
			if !ok {
				missing = append(missing, n)
				continue
			}
			if targetEnabled {
				delete(spec, "enabled")
				delete(spec, "disabled")
			} else {
				spec["enabled"] = false
				delete(spec, "disabled")
			}
			servers[n] = spec
			updated = append(updated, n)
		}
		if len(updated) > 0 {
			if err := writeMCPDoc(cfgPath, root, servers); err != nil {
				fmt.Fprintf(stderr, "Error: write %s: %v\n", cfgPath, err)
				return 1
			}
			verb := "Enabled"
			if !targetEnabled {
				verb = "Disabled"
			}
			fmt.Fprintf(stdout, "%s MCP server(s): %s\n", verb, strings.Join(updated, ", "))
		}
		if len(missing) > 0 {
			fmt.Fprintf(stderr, "Not found in %s: %s. Run `quartz mcp list` to see configured names.\n", cfgPath, strings.Join(missing, ", "))
			return 1
		}
		return 0

	case "logout":
		if len(rest) < 1 {
			fmt.Fprintln(stderr, "Usage: quartz mcp logout <name>")
			return 2
		}
		name := strings.TrimSpace(rest[0])
		authPath := defaultMCPAuthPath()
		m, err := readConfigMap(authPath)
		if err != nil {
			fmt.Fprintf(stderr, "Error: read %s: %v\n", authPath, err)
			return 1
		}
		if _, ok := m[name]; !ok {
			fmt.Fprintf(stdout, "No stored OAuth credentials for '%s'\n", name)
			return 0
		}
		delete(m, name)
		if err := writeConfigMap(authPath, m); err != nil {
			fmt.Fprintf(stderr, "Error: write %s: %v\n", authPath, err)
			return 1
		}
		fmt.Fprintf(stdout, "Logged out of MCP server '%s'\n", name)
		return 0

	default:
		fmt.Fprintf(stderr, "Error: unknown mcp action %q (expected list, show, add, remove, enable, disable, or logout)\n", action)
		return 2
	}
}
