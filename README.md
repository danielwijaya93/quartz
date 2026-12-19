# Quartz

[![PyPI](https://img.shields.io/pypi/v/quartz-agent)](https://pypi.org/project/quartz-agent/)
[![Python 3.14+](https://img.shields.io/badge/python-3.14%2B-blue)](https://www.python.org/)
[![CI](https://github.com/danielwijaya93/quartz/actions/workflows/ci.yml/badge.svg)](https://github.com/danielwijaya93/quartz/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A lightweight, token-efficient coding agent built around stateless Python cells — with an inline terminal UI and an optional mobile/web companion server.

## Why Quartz

- **Token-efficient by design:** Gives the model a Python 3.14 REPL (`ipython`) with built-in helpers (`read`, `edit`, `rg`, `outline`, `env_info`, `bash`), chaining multi-step work into fewer round-trips instead of burning tokens on dozens of shell calls.
- **Fast and light on resources:** ~162 ms CLI startup and ~43 MB per headless run, defying Python's heavy-runtime reputation.
- **Built-in non-blocking subagents:** Delegate parallel tasks to background `quartz -p` workers without blocking the main session.
- **Long-running sessions:** Background job tracking and enforced progress check-ins keep you informed while a long task runs.
- **Self-improving workflow:** Instant session search via SQLite WAL + FTS5 and user-extensible `~/.quartz/helpers.py` / `.quartz/helpers.py` functions.
- **Modern agent standard:** Progressive `SKILL.md` and MCP loading, global + repo `AGENTS.md` discovery, and multi-provider login-only auth (`~/.quartz/auth.json`) for OpenAI, OpenRouter, DeepSeek, OpenCode Go, and custom OpenAI-compatible endpoints.
- **Mobile & web terminal (`quartz serve`):** Run real Quartz sessions on your machine and control them from any browser or the native Android APK with a floating terminal helper keyboard bar.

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

The interactive dock is an inline Textual app that preserves your terminal's native scrollback. Set `QUARTZ_TUI=plain` for the line REPL (also used on Windows), `QUARTZ_THEME=<name>` to override the theme for one run (default `quartz-ansi` follows your terminal palette), and `QUARTZ_MOUSE=1` to enable mouse tracking for clicking completions and modals.

## Remote & Mobile Access (`quartz serve` + Android APK)

`quartz serve` exposes a persistent PTY server, workspace switcher, file preview/upload/download, and turn-completion notifications over HTTP/SSE.

```bash
# Localhost only (default, safest)
quartz serve

# Bind directly to your Tailscale IPv4 address (recommended for phone/tablet)
quartz serve --tailscale

# Print the saved bearer token (~/.quartz/server.json)
quartz serve --print-token
```

### Android APK
1. Download the latest `quartz-vX.Y.Z.apk` from [GitHub Releases](https://github.com/danielwijaya93/quartz/releases).
2. Enter your server URL (e.g. `http://100.x.y.z:8765` over Tailscale, or `http://127.0.0.1:8765` in Termux) and bearer token from `quartz serve`.
3. Use your normal Android keyboard with the built-in floating helper bar (`esc`, sticky `ctrl` / `alt`, `tab`, `⇧tab`, drag/tap D-pad arrows, `^C`/`^D`/`^Z`/`^L`, symbols, `home`/`end`/`pgup`/`pgdn`).

> **Security note:** `quartz serve` binds to `127.0.0.1` by default and requires a 256-bit bearer token. For remote access, use `--tailscale` (or a TLS reverse proxy) — never expose plain HTTP or `--no-auth` to the public internet. See [SECURITY.md](SECURITY.md) for details.

## Customization & Extensibility

- **Instructions:** Drop an `AGENTS.md` in your repo or `~/.quartz/` for project/global guidance.
- **Skills:** Add `SKILL.md` directories for on-demand progressive loading.
- **MCP Servers:** Configure MCP servers interactively with `/mcp`.
- **Custom Python helpers:** Add reusable functions to `~/.quartz/helpers.py` or `.quartz/helpers.py` to expose them directly inside the agent's REPL.

## Security & License

- See [SECURITY.md](SECURITY.md) for our security model and vulnerability reporting instructions.
- Released under the [MIT License](LICENSE).
