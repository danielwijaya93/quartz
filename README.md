# Quartz

[![PyPI](https://img.shields.io/pypi/v/quartz-agent)](https://pypi.org/project/quartz-agent/)
[![Python 3.14+](https://img.shields.io/badge/python-3.14%2B-blue)](https://www.python.org/)
[![CI](https://github.com/danielwijaya93/quartz/actions/workflows/ci.yml/badge.svg)](https://github.com/danielwijaya93/quartz/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A lightweight, token-efficient coding agent built around stateless Python cells — with a scrollback-native inline terminal UI, an async multi-machine email channel (supporting both Quartz's REPL loop and direct `agy acp` forwarding), and biometric mobile sudo.

## Why Quartz

- **Token-efficient by design:** Gives the model a Python 3.14 REPL (`ipython`) with built-in helpers (`read`, `edit`, `rg`, `outline`, `env_info`, `bash`), chaining multi-step work into one cell instead of burning tokens on dozens of separate tool calls.
- **Fast and light on resources:** ~162 ms CLI startup and ~43 MB per headless run.
- **Built-in non-blocking subagents:** Delegate parallel tasks to background `quartz -p` workers without blocking the main session.
- **Long-running sessions:** Background job tracking, enforced progress check-ins, and instant SQLite WAL + FTS5 session search (`search_history`, `read_session`).
- **Modern agent standard:** Progressive `SKILL.md` and MCP loading (with live hot-reload on `mcp.json`), global + repo `AGENTS.md` discovery, and user-extensible `~/.quartz/helpers.py` / `.quartz/helpers.py`.
- **Async email channel (`quartz channel`):** Send tasks from Thunderbird, Apple Mail, or [Quartz Mail](https://github.com/danielwijaya93/quartz-mail), receive Markdown HTML replies + file attachments, route across machines (`quartz@example.internal`, `macmini@example.internal`), or forward a dedicated inbox directly to an external ACP agent (`agy acp` via `--acp-direct`).
- **Biometric mobile sudo (`quartz sudo`):** Approve or deny privileged commands from your phone using FaceID/fingerprint (WebAuthn Passkey) over Tailscale HTTPS.

## What a Turn Looks Like

Instead of 6 sequential `grep` -> `read_file` -> `edit_file` -> `run_command` tool calls, Quartz batches them in a single Python cell:

```text
> Find where retry timeouts are capped and add a regression test.

╭─ ipython ──────────────────────────────────────────────────────╮
│ hits = rg("cancel_grace_s", "src/")                            │
│ print(hits)                                                    │
│ print(read("src/quartz/acp/config.py", 85, 110))               │
╰────────────────────────────────────────────────────────────────╯
✓ 12 lines matched

╭─ ipython ──────────────────────────────────────────────────────╮
│ edit("tests/acp/test_acp_config.py", old, new)                 │
│ print(bash("uv run pytest tests/acp/test_acp_config.py -q"))   │
╰────────────────────────────────────────────────────────────────╯
✓ 11 passed in 0.4s

Added the regression test in tests/acp/test_acp_config.py and verified
the suite passes (11 passed).
```

## Installation

Requires **Python 3.14+**. Recommended: install via [`uv`](https://docs.astral.sh/uv/) (automatically downloads Python 3.14 if you don't have it):

```bash
# Install uv if needed: https://docs.astral.sh/uv/getting-started/installation/
uv tool install quartz-agent
```

<details>
<summary>Other installation methods (pipx / pip / from source)</summary>

With `pipx` or `pip` (requires Python 3.14+ already installed):

```bash
pipx install quartz-agent
# or
pip install quartz-agent
```

From source (for development):

```bash
git clone https://github.com/danielwijaya93/quartz.git
cd quartz
uv tool install --editable .
```

After pulling dependency changes in `pyproject.toml` or `uv.lock`, refresh with `uv tool install --editable . --force`.

</details>

## Quick Start

Just run `quartz` in any project directory — on first run it launches an interactive ~30-second setup wizard (provider login, default model/effort, optional sandbox config & theme) and drops straight into the coding session:

```bash
quartz
```

Or run the setup wizard explicitly anytime (also configures **Direct ACP / `agy acp`** or generates `~/.srt-settings.json`):

```bash
quartz setup
```

**Supported providers:** `openrouter` *(Claude, Gemini, GPT, DeepSeek via one key)*, `openai`, `deepseek`, `opencode-go`, and `custom` *(Ollama, vLLM, LM Studio, LiteLLM, or any OpenAI-compatible endpoint)*.

> **Credentials vs `.env`:** API keys are stored only in `~/.quartz/auth.json` (`0600`) via `quartz setup` / `quartz auth login` (never read from `.env`). Non-secret overrides like `PROVIDER`, `MODEL`, and `EFFORT` can still come from environment variables or `.env`.

## Everyday Usage

```bash
# Interactive inline terminal UI (preserves native terminal scrollback)
quartz

# Headless single-turn prompt
quartz -p "Summarize this repository."

# Attach an image, PDF, audio, or video file to a headless prompt
quartz -p "Explain this diagram." --attach architecture.png

# Resume the most recent session, a specific session, or fork it
quartz -c
quartz -r <session-id-or-name>
quartz -c --fork

# Manage providers & MCP servers from the CLI
quartz auth status
quartz mcp add my-server -- npx -y @modelcontextprotocol/server-filesystem .
```

Run `quartz --help` to see all flags and subcommands (`setup`, `auth`, `mcp`, `channel`, `acp`, `sudo`).

### Essential Controls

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
| `/mcp` | Manage MCP servers interactively (hot-reloads `~/.quartz/mcp.json`) |
| `/jobs` | Live background-job dashboard: bash jobs and subagent workers |
| `/new` / `/resume` | Start a new session or resume an existing one |

Set `QUARTZ_TUI=plain` for the line REPL (also used on Windows), `QUARTZ_THEME=<name>` to override the theme for one run (default `quartz-ansi` follows your terminal palette), and `QUARTZ_MOUSE=1` to enable mouse tracking.

## Running in a Sandbox (Optional)

Quartz runs directly on your machine by default. For extra isolation during autonomous sessions, it works out of the box with lightweight OS sandboxes (SOCKS5/HTTP proxy env vars and seccomp subprocess fallbacks are handled automatically). Running `quartz setup` detects installed sandboxes, prints the exact command for your install layout, and can write a minimal `~/.srt-settings.json` scoped to your provider.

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
<summary>Minimal <code>~/.srt-settings.json</code> for Quartz (or let <code>quartz setup</code> generate it)</summary>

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

## Email Channel (`quartz channel` — Async Multi-Machine UX)

Use your normal email client (Thunderbird on Android/Desktop, Apple Mail, etc.) — or the optional [Quartz Mail](https://github.com/danielwijaya93/quartz-mail) Gmail-style JMAP webmail — as an async inbox for Quartz:
- **1 email thread = 1 resumable Quartz session** (take over any thread locally with `quartz --resume <session-id>`).
- **1 explicit mailbox = 1 machine** (e.g. `quartz@example.internal` on your laptop, `macmini@example.internal` on a Mac Mini) — no babysitting terminals, no switching SSH windows.
- **Rich deliverables:** Markdown-rendered HTML replies + file attachments (50 MB+ on self-hosted JMAP).
- **Live control:** Reply `/stop` to abort a running turn; email in plain English to update default model/effort (`~/.quartz/config.json`) or non-OAuth MCP servers (`~/.quartz/mcp.json`, hot-reloaded automatically). Keep raw API keys and interactive OAuth in local terminal or SSH.

### Option 1: Private Self-Hosted Stalwart over Tailscale *(Recommended — Unlimited)*

Run a private-only [Stalwart Mail Server](https://stalw.art/) (port 25 disabled, Let's Encrypt TLS via `tailscale cert`, JMAP for Quartz, IMAPS `993` + SMTPS `465` for Thunderbird) with **zero WebUI clicking** and secure-by-default credential isolation:

- A tiny **mailbox proxy** system service per agent mailbox runs as its own OS service account and is the only process that can read that mailbox's password (`/etc/quartz-channels/<slug>.password`).
- The Quartz/Agy **worker** services run as your normal user and talk to their proxy over a peer-UID-checked Unix socket (`/run/quartz-mail-<slug>/<slug>.sock`). Agent tool calls cannot read mailbox passwords — including your human mailbox password, which only the Quartz Mail BFF (`quartzmail` service account) can read.
- The apply script also persists the generated Stalwart admin credential to `/etc/stalwart-admin/bootstrap-admin.json`, installs the `/admin` Tailscale route, and raises local rate limits for private-server volume.

```bash
# 1. Generate the fresh secure setup (Linux native/systemd; --reset also wipes any existing Stalwart data after backup)
quartz channel setup --secure-proxy --reset --yes   --domain example.internal   --user-email you@example.internal   --inbox quartz@example.internal   --extra-inbox agy@example.internal   --hostname <host>.<tailnet>.ts.net   --webmail

# 2. Apply it (the one privileged step; creates service accounts, installs /etc credentials, starts proxies + workers)
sudo ~/.quartz/channels/apply-stalwart.sh

# 3. Verify end-to-end
quartz channel doctor
quartz channel doctor --unit-path ~/.config/systemd/user/quartz-channel-agy.service   # if you added a local agy gateway
quartz channel doctor --send-test
```

Credentials after setup: mailbox passwords live only in the service-owned `/etc` files. Use `sudo cat /etc/stalwart-admin/stalwart-credentials.txt` for the Thunderbird login card, `sudo cat /etc/stalwart-admin/bootstrap-admin.json` for the Stalwart Admin UI login at `https://<host>.<tailnet>.ts.net/admin/`, and `sudo cat /etc/quartz-mail/webmail.password` if Thunderbird needs your human mailbox password. Never send these values through chat or email.

> Existing installs: run `quartz channel setup --secure-proxy` (without `--reset`) to generate a migration apply script instead, then run it with `sudo` and re-run `quartz channel doctor`.
>
> Secure-proxy setup supports Linux/systemd hosts and macOS remote nodes. Docker installs still use the legacy direct-JMAP flow until their secure variant lands.

<details>
<summary>Non-interactive setup, adding a second machine, & proactive outbound threads</summary>

Non-interactive setup (Linux native with an extra Mac Mini mailbox + optional webmail):

```bash
quartz channel setup --secure-proxy --reset \
  --mode stalwart-native \
  --domain example.internal \
  --user-email you@example.internal \
  --inbox quartz@example.internal \
  --extra-inbox agy@example.internal \
  --hostname <host>.<tailnet>.ts.net \
  --webmail \
  --yes
```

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

On secure-proxy installs, send through the local proxy instead of reading a password file:
`quartz channel send --transport mailbox-proxy --proxy-socket /run/quartz-mail-quartz/quartz.sock --inbox quartz@example.internal --to you@example.internal --subject "Morning briefing" --body "Summary attached."`.

Replying to that email in Thunderbird automatically resumes the exact bound Quartz session.

</details>

### Option 2: Bring-Your-Own JMAP Provider (e.g. Fastmail)

```bash
quartz channel email \
  --transport jmap \
  --jmap-url https://api.fastmail.com \
  --inbox you@fastmail.com \
  --allow you@fastmail.com
```

### Direct ACP Agent Mode (`--acp-direct` / `agy acp`)

Prefer driving an external ACP coding agent (such as **`agy acp`**) through your email inbox instead of Quartz's own LLM + Python REPL? `--acp-direct` forwards turns verbatim over stdio JSON-RPC with resumable per-thread ACP sessions, non-interactive permission handling, and a lightweight session runtime (no Quartz LLM credentials or IPython kernels required):

```bash
# 1. Authenticate your ACP agent once in a terminal, then configure & probe it:
agy acp --login
quartz setup --acp          # interactive wizard: probes agy acp & writes ~/.quartz/acp.json
# or probe directly without sending any prompt:
quartz acp doctor

# 2. Install a dedicated systemd unit (defaults to quartz-channel-agy.service & agy-state.db,
#    so it runs cleanly alongside quartz-channel-email.service):
quartz channel systemd \
  --inbox agy@example.internal \
  --allow you@example.internal \
  --jmap-url https://<host>.<tailnet>.ts.net \
  --password-file ~/.quartz/channels/agy-jmap.password \
  --acp-direct \
  --install

systemctl --user daemon-reload && systemctl --user enable --now quartz-channel-agy.service
```

<details>
<summary>Optional <code>~/.quartz/acp.json</code> configuration (defaults work out of the box)</summary>

```json
{
  "enabled": true,
  "command": "agy",
  "mode": "auto",
  "model": null,
  "thought_level": null,
  "timeout_s": 1800,
  "idle_process_timeout_s": 1800,
  "permission_policy": {
    "read": true,
    "search": true,
    "think": true,
    "fetch": true,
    "edit": true,
    "delete": true,
    "move": true,
    "execute": true,
    "other": true
  }
}
```

- `model` and `thought_level` stay pinned per email thread for prompt-cache stability.
- `mode` (`auto`, `accept-edits`, or `plan`) follows live config on every turn.

</details>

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

<details>
<summary>Other <code>quartz sudo</code> commands (backup passkey, async requests, webhooks, uninstall)</summary>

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

</details>

## Customization & Extensibility

- **Instructions:** Drop an `AGENTS.md` in your repo or `~/.quartz/` for project/global guidance.
- **Skills:** Add `SKILL.md` directories for on-demand progressive loading.
- **MCP Servers:** Configure MCP servers interactively with `/mcp` or `quartz mcp add`.
- **Custom Python helpers:** Add reusable functions to `~/.quartz/helpers.py` or `.quartz/helpers.py` to expose them directly inside the agent's REPL.

## Security & License

- See [SECURITY.md](SECURITY.md) for our security model and vulnerability reporting instructions.
- Released under the [MIT License](LICENSE).
