# Quartz

[![PyPI](https://img.shields.io/pypi/v/quartz-agent)](https://pypi.org/project/quartz-agent/)
[![Python 3.14+](https://img.shields.io/badge/python-3.14%2B-blue)](https://www.python.org/)
[![CI](https://github.com/danielwijaya93/quartz/actions/workflows/ci.yml/badge.svg)](https://github.com/danielwijaya93/quartz/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A lightweight, token-efficient coding agent built around stateless Python cells — with an inline terminal UI and an async multi-machine email channel.

## Why Quartz

- **Token-efficient by design:** Gives the model a Python 3.14 REPL (`ipython`) with built-in helpers (`read`, `edit`, `rg`, `outline`, `env_info`, `bash`), chaining multi-step work into fewer round-trips instead of burning tokens on dozens of shell calls.
- **Fast and light on resources:** ~162 ms CLI startup and ~43 MB per headless run, defying Python's heavy-runtime reputation.
- **Built-in non-blocking subagents:** Delegate parallel tasks to background `quartz -p` workers without blocking the main session.
- **Long-running sessions:** Background job tracking and enforced progress check-ins keep you informed while a long task runs.
- **Self-improving workflow:** Instant session search via SQLite WAL + FTS5 (`bm25()`) exposed directly to the agent (`search_history`, `read_session`) and user-extensible `~/.quartz/helpers.py` / `.quartz/helpers.py` functions.
- **Modern agent standard:** Progressive `SKILL.md` and MCP loading (with live hot-reload on `mcp.json`), global + repo `AGENTS.md` discovery, and multi-provider login-only auth (`~/.quartz/auth.json`) for OpenAI, OpenRouter, DeepSeek, OpenCode Go, and custom OpenAI-compatible endpoints.
- **Async email channel (`quartz channel`):** Send tasks from Thunderbird / any email client, receive formatted replies + file attachments, route across machines (`quartz@example.internal`, `macmini@example.internal`), and kick off proactive cron-to-email threads that resume on reply.
- **Biometric mobile sudo (`quartz sudo`):** Approve or deny privileged commands from your phone using FaceID/fingerprint (WebAuthn Passkey) over Tailscale HTTPS — zero root shell, zero password sharing, cryptographic command binding.

## Installation

Requires **Python 3.14+**. The fastest way is via [`uv`](https://docs.astral.sh/uv/), which automatically downloads Python 3.14 if you don't have it yet:

```bash
# Install uv if needed: https://docs.astral.sh/uv/getting-started/installation/
uv tool install quartz-agent
```

Or with `pipx` / `pip` (when Python 3.14+ is already installed):

```bash
pipx install quartz-agent
# or
pip install quartz-agent
```

<details>
<summary>Install from source (for development)</summary>

```bash
git clone https://github.com/danielwijaya93/quartz.git
cd quartz
uv tool install --editable .
```

After pulling dependency changes in `pyproject.toml` or `uv.lock`, refresh with `uv tool install --editable . --force`.

</details>

## Quick Start

1. **Log in to a provider** (credentials are stored in `~/.quartz/auth.json` with `0600` permissions, never read from `.env`):

   ```bash
   quartz auth login
   ```

2. **Start coding (direct / unsandboxed):**

   ```bash
   # Interactive inline terminal UI
   quartz

   # Headless single-turn prompt
   quartz -p "Summarize this repository."
   ```

   Want OS-level filesystem and network isolation? See [Running in a Sandbox](#running-in-a-sandbox-optional).

## Running in a Sandbox (Optional)

Quartz runs directly on your machine by default. For extra isolation during autonomous sessions, it works out of the box with lightweight OS sandboxes (SOCKS5/HTTP proxy env vars and seccomp subprocess fallbacks are handled automatically):

### Option 1: [Nono](https://github.com/nolabs-ai/nono) (Linux Landlock / macOS Seatbelt — zero config)

Grants write access only to the current repo and `~/.quartz` (hiding `~/.ssh`, `~/.aws`, and the rest of `$HOME`):

```bash
nono run \
  --allow-cwd \
  --allow ~/.quartz \
  --read ~/.local/share/uv \
  --read ~/.local/bin \
  -- quartz
```

> If you installed Quartz from source with `uv tool install --editable .`, also pass `--read /path/to/quartz`. Add `--allow /tmp` if your Nono profile restricts `/tmp`.

### Option 2: [Anthropic Sandbox Runtime (`srt`)](https://github.com/anthropics/sandbox-runtime) (Linux `bubblewrap` / macOS Seatbelt + domain allowlist)

Adds domain-level outbound network filtering alongside filesystem confinement:

```bash
# Interactive or headless
srt -- quartz
srt -- quartz -p "Run tests and fix failures."
```

<details>
<summary>Minimal <code>~/.srt-settings.json</code> for Quartz</summary>

```json
{
  "network": {
    "allowedDomains": [
      "openrouter.ai",
      "api.openai.com",
      "api.deepseek.com",
      "opencode.ai"
    ],
    "deniedDomains": []
  },
  "filesystem": {
    "denyRead": ["~/.ssh", "~/.aws", "~/.gnupg"],
    "allowWrite": [".", "~/.quartz", "/tmp"]
  }
}
```

Trim `allowedDomains` to the provider(s) you use, and add any extra hosts your tools or HTTP MCP servers need (e.g. `pypi.org`, `github.com`).

</details>

### Option 3: Docker

For container isolation, build from the included [`Dockerfile`](Dockerfile):

```bash
docker build -t quartz .
docker run --rm -it \
  --cap-drop=ALL --security-opt=no-new-privileges \
  -v "$PWD:/workspace" \
  -v "$HOME/.quartz:/home/quartz/.quartz" \
  quartz --cwd /workspace
```

## Essential Controls

| Input | Action |
| --- | --- |
| `Enter` | Submit prompt or steer a running turn |
| `Ctrl+J` | Insert a newline (a trailing `\` + Enter also continues the line) |
| `Up` / `Down` | Cycle `/command` and `@file` completions (otherwise walk history) |
| `Tab` | Accept the highlighted `/command` or `@file` completion |
| `Esc` | Abort the running turn |
| `Ctrl+C` | Abort the turn, clear the draft, or exit |
| `Ctrl+Q` | Toggle Enter-to-steer / Enter-to-queue while a turn runs |
| `Ctrl+Shift+P` | Search every slash command (command palette) |
| `/login` | Authenticate or switch provider credentials |
| `/model` / `/settings` | Change model, effort, or session settings |
| `/theme` | Preview and switch themes (saved to `~/.quartz/config.json`) |
| `/jobs` | Live background-job dashboard: bash jobs and subagent workers |
| `/new` / `/resume` | Start a new session or resume an existing one |

The interactive dock is a native ANSI inline dock that preserves your terminal's native scrollback. Set `QUARTZ_TUI=plain` for the line REPL (also used on Windows), `QUARTZ_THEME=<name>` to override the theme for one run (default `quartz-ansi` follows your terminal palette), and `QUARTZ_MOUSE=1` to enable mouse tracking for clicking completions and modals.

## Email Channel (`quartz channel` — Async Multi-Machine UX)

Use your normal email client (Thunderbird on Android/Desktop, Apple Mail, etc.) — or the optional [Quartz Mail](https://github.com/danielwijaya93/quartz-mail) Gmail-style JMAP webmail — as an async inbox for Quartz:
- **1 email thread = 1 resumable Quartz session** (take over any thread locally with `quartz --resume <session-id>`).
- **1 explicit mailbox = 1 machine** (e.g. `quartz@example.internal` on your laptop, `macmini@example.internal` on a Mac Mini) — no babysitting terminals, no switching SSH windows.
- **Rich deliverables:** Markdown-rendered HTML replies + file attachments (50 MB+ on self-hosted JMAP).
- **Live control:** Reply `/stop` to abort a running turn; email in plain English to update default model/effort (`~/.quartz/config.json`) or non-OAuth MCP servers (`~/.quartz/mcp.json`, hot-reloaded automatically). Keep raw API keys and interactive OAuth in local terminal or SSH.

### Option 1: Private Self-Hosted Stalwart over Tailscale *(Recommended — Unlimited)*

Run a private-only [Stalwart Mail Server](https://stalw.art/) (port 25 disabled, Let's Encrypt TLS via `tailscale cert`, JMAP for Quartz, IMAPS `993` + SMTPS `465` for Thunderbird) with **zero WebUI clicking**:

```bash
# 1. Guided setup wizard (supports Docker Compose or Linux native systemd)
quartz channel setup

#    Or non-interactive (example: Linux native with extra Mac Mini mailbox + optional webmail):
quartz channel setup \
  --mode stalwart-native \
  --domain example.internal \
  --user-email you@example.internal \
  --inbox quartz@example.internal \
  --extra-inbox macmini@example.internal \
  --webmail \
  --yes

# 2. Apply the generated Stalwart bootstrap script (native: apply-stalwart.sh, Docker: bootstrap.sh)
sudo ~/.quartz/channels/apply-stalwart.sh

# 3. Start the user email daemon (and quartz-mail.service if --webmail was enabled) and verify end-to-end
systemctl --user daemon-reload && systemctl --user enable --now quartz-channel-email.service
systemctl --user enable --now quartz-mail.service   # if --webmail was enabled
quartz channel doctor --send-test
```

Open `~/.quartz/channels/stalwart-credentials.txt` (`0600`) for your auto-generated Thunderbird login card, optional Quartz Mail URL (`https://<host>.<tailnet>.ts.net/mail/`), and secondary-machine command.

**Adding a second machine (e.g. Mac Mini):**

1. On your Stalwart host, create the new mailbox (auto-detects native vs Docker, leaves existing accounts untouched):
   ```bash
   quartz channel add-account macmini@example.internal
   sudo ~/.quartz/channels/add-account-macmini.sh
   ```
   Copy the generated password (and pre-filled remote command) from `~/.quartz/channels/stalwart-credentials.txt`.

2. On the second machine, link it and verify:
   ```bash
   quartz channel setup --mode remote-node
   quartz channel doctor --send-test
   ```

**Proactive outbound threads (cron / background jobs emailing you first):**
```bash
quartz channel send \
  --transport jmap \
  --jmap-url https://<host>.<tailnet>.ts.net \
  --inbox quartz@example.internal \
  --to you@example.internal \
  --subject "Morning briefing" \
  --body "Summary attached." \
  --attach report.pdf \
  --bind-current-session
```
Replying to that email in Thunderbird automatically resumes the exact bound Quartz session.

### Option 2: Bring-Your-Own JMAP Provider (e.g. Fastmail)

```bash
quartz channel email \
  --transport jmap \
  --jmap-url https://api.fastmail.com \
  --inbox you@fastmail.com \
  --allow you@fastmail.com
```

### Channel Documentation
- [Private Stalwart Setup Guide](docs/STALWART_SETUP.md) — automated quickstart & manual reference
- [Maintenance & Troubleshooting](docs/CHANNEL_MAINTENANCE.md) — health checks, 90-day cert renewal, backups, and troubleshooting playbook
- [Interactive Architecture Diagram](docs/quartz-architecture.html) — end-to-end topology & data flows

## Mobile Sudo Approval (`quartz sudo` — Biometric Passkey over Tailscale)

Let Quartz request one-off privileged commands while you are away from your keyboard, and approve or deny each command from your phone using **phone biometrics (WebAuthn / Passkey)** over **Tailscale HTTPS**:

- **Zero password sharing & zero shell:** Commands execute via `execve` with absolute root-owned binary paths, `/root` cwd, minimal environment, bounded 64 KiB output tails, and process-group timeouts.
- **Cryptographic command binding & TOCTOU protection:** Each biometric approval signs a challenge bound to the exact `argv` and SHA-256 hashes of any non-root file arguments, which are re-verified right before execution.
- **Privilege-separated:** The root broker accepts no network connections and runs commands without a shell; the unprivileged web UI (`sudobroker` on Linux, `_www` on macOS) serves over a `0600` Unix socket in its own `0700` runtime directory, exposed exclusively to your tailnet via `tailscale serve` on a dedicated origin (`:9443`). Outbound wake-up emails carry only a link and hold zero approval power.

### Prerequisites

- **Linux** (`systemd`) or **macOS** (`launchd`) with `tailscale` connected (MagicDNS + HTTPS enabled on your tailnet).
- On Linux: system `python3-cryptography` (Debian/Ubuntu: `sudo apt install python3-cryptography`). On macOS, `quartz sudo setup` automatically creates a root-owned venv with `cryptography`.
- Optional `qrencode` for terminal QR codes; a phone with biometrics connected to the same tailnet.

### Setup & Usage

```bash
# 1. Automated setup: installs immutable root-owned runtime, systemd/launchd services,
#    Tailscale HTTPS (:9443), auto-detects quartz-channel email for wake-up pings,
#    and prompts you to enroll your phone's passkey via link/QR code.
sudo PYTHONDONTWRITEBYTECODE=1 "$(which quartz)" sudo setup

# 2. Verify all layers (runtime, services, sockets, Tailscale serve, passkeys)
sudo PYTHONDONTWRITEBYTECODE=1 "$(which quartz)" sudo doctor

# 3. Test a privileged command (sends wake-up email -> open link -> tap Approve with Biometrics)
sudo-req --reason "Test biometric approval" -- /usr/bin/id
```

**Other commands:**

```bash
# Enroll a backup phone/passkey
sudo PYTHONDONTWRITEBYTECODE=1 "$(which quartz)" sudo enroll --label "Backup Phone"

# Non-blocking request (returns request_id immediately) & status check
sudo-req --async --reason "Update apt cache" -- /usr/bin/apt-get update
quartz sudo status <request_id>

# Use a webhook (ntfy / Pushover / Telegram) instead of email for wake-up pings
sudo PYTHONDONTWRITEBYTECODE=1 "$(which quartz)" sudo setup --notify webhook --webhook-url https://ntfy.sh/my-topic

# Remove services, runtime, and (with --purge) /etc/quartz-sudo & logs
sudo PYTHONDONTWRITEBYTECODE=1 "$(which quartz)" sudo uninstall --purge
```

## Customization & Extensibility

- **Instructions:** Drop an `AGENTS.md` in your repo or `~/.quartz/` for project/global guidance.
- **Skills:** Add `SKILL.md` directories for on-demand progressive loading.
- **MCP Servers:** Configure MCP servers interactively with `/mcp`.
- **Custom Python helpers:** Add reusable functions to `~/.quartz/helpers.py` or `.quartz/helpers.py` to expose them directly inside the agent's REPL.

## Security & License

- See [SECURITY.md](SECURITY.md) for our security model and vulnerability reporting instructions.
- Released under the [MIT License](LICENSE).
