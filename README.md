# Quartz

A lightweight, token-efficient coding agent built around stateless Python cells.

## Why Quartz

- **Token-efficient by design:** Gives the model a Python 3.14 REPL (`ipython`) with built-in helpers (`read`, `edit`, `rg`, `outline`, `env_info`, `bash`), chaining multi-step work into fewer round-trips instead of burning tokens on dozens of shell calls.
- **Fast and light on resources:** ~162 ms CLI startup and ~43 MB per headless run, defying Python's heavy-runtime reputation.
- **Built-in non-blocking subagents:** Delegate parallel tasks to background `quartz -p` workers without blocking the main session.
- **Long-running sessions:** background job tracking and enforced progress check-ins keep you informed while a long task runs.
- **Self-improving workflow:** Instant session search via SQLite WAL + FTS5 and user-extensible `~/.quartz/helpers.py` / `.quartz/helpers.py` functions.
- **Modern agent standard:** Progressive `SKILL.md` and MCP loading, global + repo `AGENTS.md` discovery, and multi-provider login-only auth (`~/.quartz/auth.json`) for Google Antigravity, OpenAI, OpenRouter, DeepSeek, OpenCode Go, and custom endpoints.

## Installation

Requires **Python >= 3.14** and [`uv`](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/danielwijaya93/quartz.git
cd quartz
uv tool install --editable .
```

> After pulling dependency changes in `pyproject.toml` or `uv.lock`, refresh with `uv tool install --editable . --force`.

## First-Time Usage

1. **Log in to a provider** (credentials are stored in `~/.quartz/auth.json`, never read from `.env`):

   ```bash
   quartz auth login
   ```

2. **Start coding:**

   ```bash
   # Interactive terminal UI
   quartz

   # Headless single-turn prompt
   quartz -p "Summarize this repository."
   ```

## Essential Controls

| Input | Action |
| --- | --- |
| `Enter` | Submit prompt or steer a running turn |
| `Ctrl+J` | Insert a newline (a trailing `\` + Enter also continues the line) |
| `Tab` / `Shift+Tab` | Cycle `/command` and `@file` completions |
| `Esc` | Abort the running turn |
| `Ctrl+C` | Abort the turn, clear the draft, or exit |
| `Ctrl+Q` | Toggle Enter-to-steer / Enter-to-queue while a turn runs |
| `Ctrl+Shift+P` | Search every slash command (command palette) |
| `/login` | Authenticate or switch provider credentials |
| `/model` / `/settings` | Change model, effort, or session settings |
| `/theme` | Preview and switch themes (saved to config) |
| `/jobs` | Live background-job dashboard: bash jobs and subagent workers |
| `/new` / `/resume` | Start a new session or resume an existing one |

The interactive dock is an inline Textual app that keeps your conversation in the terminal's scrollback. `QUARTZ_TUI=plain` runs the line REPL instead, which is also what Windows uses (Textual has no inline driver there), `/theme` picks any Textual theme with live preview (default `quartz-ansi`, which follows your terminal palette; the choice is saved in `~/.quartz/config.json` and `QUARTZ_THEME` overrides it for one run). The dock never paints a background: it composites onto your terminal's canvas, and a theme only supplies accents (`$accent`, `$success`, `$warning`, `$error`), which the transcript's Rich output uses too. ANSI themes such as `quartz-ansi` keep even those on your terminal's palette., and `QUARTZ_MOUSE=1` enables mouse tracking for clicking completions and modals.
