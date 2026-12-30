# Quartz

[![CI](https://github.com/danielwijaya93/quartz/actions/workflows/ci.yml/badge.svg)](https://github.com/danielwijaya93/quartz/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/danielwijaya93/quartz)](https://github.com/danielwijaya93/quartz/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A lightweight, single-binary Go coding agent (v2.1.0) with Go-native tools, an inline scrollback-native terminal UI, an async multi-machine email channel (supporting both Quartz's agent loop and direct `agy acp` forwarding), and biometric mobile sudo.

## Why Quartz

- **Single static binary:** Zero Python runtime required for everyday coding, editing, search, shell, MCP, email gateway, or mobile sudo. Prebuilt static binaries for Linux (`amd64`/`arm64`), macOS (`arm64`), and Termux on Android (`arm64`).
- **Go-native core tools:** Built-in tools for `read`, `edit`, `write`, `ls`, `find`, `rg`, `bash` (with background jobs), `update_todo`, `attach_file`, `view_image`, and `mcp__<server>__<tool>` — plus an optional stateless `python` escape hatch for ad-hoc scripting and math.
- **Fast and light on resources:** Native Go startup and low idle memory across laptops, Mac Minis, and Termux devices.
- **Built-in documentation:** All four core docs (`README`, `CHANNEL_MAINTENANCE`, `STALWART_SETUP`, `SECURITY_MODEL`) are embedded directly inside the binary — run `quartz docs` offline anywhere.
- **Modern agent standards:** Progressive `SKILL.md` loading, `AGENTS.md` / `CLAUDE.md` discovery, MCP server management (`~/.quartz/mcp.json` with hot-reload and `~/.quartz/mcp_auth.json` credentials), and per-session scratch directories (`~/.quartz/scratch/<session-id>`).
- **Async email channel (`quartz channel`):** Send tasks from Thunderbird, Apple Mail, or [Quartz Mail](https://github.com/danielwijaya93/quartz-mail), receive Markdown HTML replies and file attachments, route across machines (`quartz@example.internal`, `macmini@example.internal`), or forward a dedicated inbox directly to an external ACP agent (`agy acp` via `--acp-direct`).
- **Biometric mobile sudo (`quartz sudo`):** Approve or deny privileged commands from your phone using FaceID/fingerprint (WebAuthn Passkey) over Tailscale HTTPS.

## What a Turn Looks Like

Quartz runs Go-native tools directly (with parallel execution for consecutive read-only calls) and keeps `python` available as a stateless escape hatch when scripting helps:

```text
> Find where retry timeouts are capped and add a regression test.

[rg] "cancel_grace_s" internal/
[read] internal/acp/config.go:85-110
  -> 12 matches; read 26 lines

[edit] internal/acp/config_test.go
[bash] go test -race ./internal/acp/...
  -> ok github.com/danielwijaya93/quartz/internal/acp  0.4s

Added the regression test in internal/acp/config_test.go and verified
the suite passes.
```

## Installation

### Quick Install (GitHub Releases)

Install or upgrade the standalone Go binary via `scripts/install-go.sh` (downloads the matching release artifact and verifies SHA-256 against `SHA256SUMS.txt` before installing):

```bash
# Linux (amd64 / arm64) or macOS (arm64) -> /usr/local/bin/quartz
curl -fsSL https://raw.githubusercontent.com/danielwijaya93/quartz/main/scripts/install-go.sh | sudo sh

# Termux on Android (arm64) -> $PREFIX/bin/quartz
curl -fsSL https://raw.githubusercontent.com/danielwijaya93/quartz/main/scripts/install-go.sh | sh

# Pin a specific release tag (e.g. v2.1.0)
curl -fsSL https://raw.githubusercontent.com/danielwijaya93/quartz/main/scripts/install-go.sh | VERSION=v2.1.0 sudo -E sh
```

Release assets published on [GitHub Releases](https://github.com/danielwijaya93/quartz/releases):

- `quartz-linux-amd64`
- `quartz-linux-arm64`
- `quartz-darwin-arm64`
- `quartz-android-arm64`
- `SHA256SUMS.txt`

### Build from Source

```bash
git clone https://github.com/danielwijaya93/quartz.git
cd quartz
make build                  # builds dist/quartz-go
# or build directly:
go build -o quartz ./cmd/quartz
```

Run tests and vet:

```bash
make vet                    # go vet ./...
make test                   # go test -race ./...
```

## Quick Start

Configure a provider API key, then launch the interactive TUI in any project directory:

```bash
# Log in to a provider (stores credentials in ~/.quartz/auth.json with mode 0600)
quartz auth login

# Optional: inspect or set defaults in ~/.quartz/config.json
quartz config show
quartz config set provider openrouter
quartz config set effort medium

# Start the interactive terminal UI
quartz
```

**Supported providers:** `openrouter` *(Claude, Gemini, GPT, DeepSeek via one key)*, `openai`, `deepseek`, `opencode-go`, and `custom` *(Ollama, vLLM, LM Studio, LiteLLM, or any OpenAI-compatible endpoint)*.

> **Credentials vs `.env`:** API keys are stored only in `~/.quartz/auth.json` (`0600`) via `quartz auth login` / `quartz auth set` (or `/login` inside the TUI).

## Everyday Usage

```bash
# Interactive inline terminal UI (preserves native terminal scrollback)
quartz

# Headless single-turn prompt (use '-' to read prompt from stdin)
quartz -p "Summarize this repository."
echo "Explain main.go" | quartz -p -

# Attach an image file to a headless prompt (--image and --attach are aliases, repeatable)
quartz -p "Explain this diagram." --image architecture.png
quartz -p "Compare these." --attach before.png --attach after.png

# Headless JSON output, provider/model/effort overrides, or ACP mode
quartz -p "Check CI config." --json
quartz -p "Review diff." --provider openrouter --model anthropic/claude-sonnet-4 --effort high
quartz -p "Fix failing test." --acp --max-turns 20

# Resume the most recent session, a specific session (by ID, prefix, or name), or fork it
quartz -c
quartz --continue
quartz -r <session-id-or-name>
quartz --resume <session-id-or-name> --fork
```

### Full CLI Surface

```text
quartz auth <list|status|set|login|delete|logout>
quartz config <show|get <key>|set <key> <value>>
quartz sessions <list|show <id>|delete <id>>
quartz mcp <list|show|add|remove|enable|disable|logout>
quartz acp doctor [--cwd <dir>] [--json]
quartz docs [list|<topic>|search <query>]
quartz channel <email|send|status|mailbox-proxy|doctor|systemd>
quartz sudo <broker|web|req|status|doctor|restart|systemd>
```

Common flags: `-h`/`--help`, `-v`/`-V`/`--version`, `--cwd <dir>`, `--provider <name>`, `--model <id>`, `--effort <low|medium|high|xhigh|max>`, `--verbose`, `--no-meter`, `--progress-every <N>`.

### Embedded Documentation (`quartz docs`)

```bash
quartz docs list                  # list embedded topics and sizes
quartz docs README                # print README
quartz docs CHANNEL_MAINTENANCE   # print channel ops & troubleshooting guide
quartz docs STALWART_SETUP        # print Stalwart setup guide
quartz docs SECURITY_MODEL        # print security model & trust boundaries
quartz docs search mailbox-proxy  # case-insensitive search across all embedded docs
```

### TUI Slash Commands & Controls

| Input | Action |
| --- | --- |
| `Ctrl+P` | Open command palette |
| `Ctrl+O` | Inspect last completed turn |
| `Esc` | Abort a running turn, or dismiss below-dock output |
| `Ctrl+C` | Abort turn / clear draft / double `Ctrl+C` to exit |
| `!<cmd>` | Run a local shell command |
| `@file` | Attach or mention a workspace file |
| `/help` | Show slash commands and keybindings |
| `/model` | Switch model |
| `/effort` | Set reasoning effort (`low`, `medium`, `high`, `xhigh`, `max`) |
| `/settings` | Edit preferences and defaults |
| `/theme` | Switch the TUI color theme |
| `/login` / `/logout` | Log in to or remove stored provider credentials |
| `/continue` / `/sessions` | Browse and resume saved sessions |
| `/session` | Switch or inspect the current session |
| `/rename` | Rename the current session |
| `/mcp` | Inspect configured MCP servers |
| `/jobs` | View and manage background jobs |
| `/helpers` | Inspect built-in & custom helpers |
| `/prompt` | Inspect the assembled system prompt |
| `/usage` | Show token usage and cost |
| `/status` | Show session & runtime status |
| `/todo` | Show or update task checklist |
| `/compact` | Compact conversation context |
| `/reset` | Start a fresh conversation |
| `/diff` | Show git diff summary |
| `/trace` | Inspect recent tool calls |
| `/verbose` | Toggle verbose tool output |
| `/scratch` | Show session scratch directory |
| `/attach` | Attach a file to the next prompt |
| `/bg` | Manage background shell jobs (`/bg kill <id>`) |
| `/exit` | Exit Quartz |

## Built-in Tools

Quartz exposes Go-native core tools directly to the model:

| Tool | Purpose |
| --- | --- |
| `read` | Read file contents with optional line ranges |
| `edit` | Targeted text replacement edits |
| `write` | Create or overwrite files |
| `ls` | List directory contents |
| `find` | Find files by pattern |
| `rg` | Fast regex search across files |
| `bash` | Execute shell commands with optional background job detach |
| `update_todo` | Maintain the session task checklist |
| `attach_file` | Attach files to outbound channel replies |
| `view_image` | Inspect local images via multimodal message parts |
| `mcp__*` | Tools discovered from configured MCP servers (`~/.quartz/mcp.json`) |
| `python` | Optional stateless Python escape hatch (no persistent REPL daemon) |

## Running in a Sandbox (Optional)

Quartz runs directly on your machine by default. For extra isolation during autonomous sessions, run the standalone binary inside an OS sandbox or Docker.

### Option 1: Docker

Build from the included [`Dockerfile`](Dockerfile), log in once to populate `~/.quartz/auth.json`, then run:

```bash
docker build -t quartz .

# First time only (if ~/.quartz/auth.json is not already configured on the host):
docker run --rm -it \
  -v "$HOME/.quartz:/home/quartz/.quartz" \
  quartz auth login

# Run Quartz against the current repo:
docker run --rm -it \
  --cap-drop=ALL --security-opt=no-new-privileges \
  -v "$PWD:/workspace" \
  -v "$HOME/.quartz:/home/quartz/.quartz" \
  quartz --cwd /workspace
```

## Email Channel (`quartz channel`)

Use your normal email client (Thunderbird on Android/Desktop, Apple Mail, etc.) — or the optional [Quartz Mail](https://github.com/danielwijaya93/quartz-mail) JMAP webmail — as an async inbox for Quartz:

- **1 email thread = 1 resumable Quartz session** (take over any thread locally with `quartz -r <session-id>`).
- **1 explicit mailbox = 1 machine** (e.g. `quartz@example.internal` on your laptop, `macmini@example.internal` on a Mac Mini).
- **Rich deliverables:** Markdown-rendered HTML replies and file attachments (50 MB default limit on self-hosted JMAP).
- **Privilege-separated mailbox proxy:** Each agent mailbox can run behind `quartz channel mailbox-proxy` under its own OS service account, keeping mailbox passwords out of the worker's user account.

### Common Commands

```bash
# Start a gateway worker using a secure mailbox-proxy socket
quartz channel email \
  --transport mailbox-proxy \
  --proxy-socket /run/quartz-mail-quartz/quartz.sock \
  --inbox quartz@example.internal \
  --allow you@example.internal

# Start a gateway worker using direct JMAP (e.g. Fastmail, Docker, or Termux)
quartz channel email \
  --transport jmap \
  --jmap-url https://api.fastmail.com \
  --inbox you@fastmail.com \
  --allow you@fastmail.com

# Run a dedicated mailbox-proxy daemon (typically as its own service account)
quartz channel mailbox-proxy \
  --socket /run/quartz-mail-quartz/quartz.sock \
  --inbox quartz@example.internal \
  --jmap-url https://<host>.<tailnet>.ts.net \
  --password-file /etc/quartz-channels/quartz.password \
  --allowed-uid <worker-uid>

# Send a proactive outbound email (optionally bound to a session ID)
quartz channel send \
  --transport mailbox-proxy \
  --proxy-socket /run/quartz-mail-quartz/quartz.sock \
  --inbox quartz@example.internal \
  --to you@example.internal \
  --subject "Morning briefing" \
  --body "Summary attached." \
  --attach report.pdf \
  --session-id <session-id>

# Inspect recorded email threads, check health, or generate systemd units
quartz channel status
quartz channel doctor --transport mailbox-proxy --proxy-socket /run/quartz-mail-quartz/quartz.sock --inbox quartz@example.internal
quartz channel systemd --kind channel-email --proxy-socket /run/quartz-mail-quartz/quartz.sock --inbox quartz@example.internal --allow you@example.internal
quartz channel systemd --kind channel-proxy --name quartz --user quartzsvc --group quartzsvc --inbox quartz@example.internal --jmap-url https://<host>.<tailnet>.ts.net --password-file /etc/quartz-channels/quartz.password
```

### Direct ACP Agent Mode (`--acp-direct` / `agy acp`)

Prefer driving an external ACP coding agent (such as `agy acp`) through your email inbox instead of Quartz's own LLM loop? `--acp-direct` forwards turns over stdio JSON-RPC with resumable per-thread ACP sessions:

```bash
# Authenticate your ACP agent once, then probe it
agy acp --login
quartz acp doctor
quartz acp doctor --json

# Run an email gateway forwarding directly to ACP
quartz channel email \
  --acp-direct \
  --transport mailbox-proxy \
  --proxy-socket /run/quartz-mail-agy/agy.sock \
  --inbox agy@example.internal \
  --allow you@example.internal
```

### Channel Documentation

- [Private Stalwart Setup Guide](docs/STALWART_SETUP.md) — server setup, accounts, TLS, proxy/worker units
- [Maintenance & Troubleshooting](docs/CHANNEL_MAINTENANCE.md) — health checks, cert renewal, backups, troubleshooting
- [Security Model](docs/SECURITY_MODEL.md) — trust boundaries and mailbox-proxy isolation

## Mobile Sudo Approval (`quartz sudo`)

Let Quartz request one-off privileged commands while you are away from your keyboard, and approve or deny each command from your phone using **WebAuthn / Passkey biometrics** over **Tailscale HTTPS**:

- **Zero password sharing & zero shell:** Commands execute via `execve` with absolute root-owned binary paths, `/root` cwd, minimal environment, bounded output tails, and process-group timeouts.
- **Cryptographic command binding & TOCTOU protection:** Each approval signs a challenge bound to the exact `argv` and SHA-256 hashes of non-root file arguments, re-verified right before execution.
- **Privilege-separated:** The root broker accepts no network connections; the unprivileged web UI (`sudobroker` on Linux, `_www` on macOS) serves over a Unix socket exposed to your tailnet via `tailscale serve`.

### Commands

```bash
# Submit a synchronous request (blocks until approved/denied)
quartz sudo req --reason "Update apt cache" -- /usr/bin/apt-get update

# Submit an async request (returns request_id immediately) and check status
quartz sudo req --async --reason "Check id" -- /usr/bin/id
quartz sudo status <request_id>

# Verify runtime, services, sockets, and passkey configuration
quartz sudo doctor

# Recreate runtime directories and restart broker + web daemons (Linux systemd or macOS launchd)
sudo quartz sudo restart

# Generate systemd units for sudo-broker or sudo-web
quartz sudo systemd --kind sudo-broker --group <worker-group>
quartz sudo systemd --kind sudo-web --web-user sudobroker
```

> **macOS reboot note:** `/var/run` is cleared on every macOS reboot. Run `sudo quartz sudo restart` to recreate runtime directories and bounce both `com.quartz.sudo.broker` and `com.quartz.sudo.web`.

## Customization & Extensibility

- **Instructions:** Drop an `AGENTS.md` (or `CLAUDE.md`) in your repo or `~/.quartz/` for project/global guidance.
- **Skills:** Add `SKILL.md` directories for on-demand progressive loading (`/<skill-name>` in the TUI).
- **MCP Servers:** Configure MCP servers with `quartz mcp add` / `quartz mcp show` / `quartz mcp list` (stored in `~/.quartz/mcp.json`, OAuth tokens in `~/.quartz/mcp_auth.json`).

## Security & License

- See [docs/SECURITY_MODEL.md](docs/SECURITY_MODEL.md) for the email channel and mailbox-proxy security model.
- Released under the [MIT License](LICENSE).
