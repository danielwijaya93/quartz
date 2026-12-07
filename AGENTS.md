# Agent Guidelines & Development Workflow

## Operating Model & Identity
- **User (Daniel Wijaya)** directs vision, requirements, architecture, and approvals; does not write code or run Git/GitHub commands.
- **AI Agent** owns implementation, unit tests (`tests/`), Git/PRs, CI checks, and releases.
- **Repo**: `danielwijaya93/quartz` | **PyPI**: `quartz-agent` | **CLI**: `quartz` (`uv tool install --editable .`) | **Default branch**: `main` | **Git Author**: `User <37643906+danielwijaya93@users.noreply.github.com>`

## Engineering Standards
- **Smallest complete change**: Reuse existing helpers, layers (`core/`), and conventions (`asyncio`, SQLite WAL, `schemas.py` -> `export_web_schema.py`); skip unrequested abstractions, wrappers, or boilerplate. Deletion beats addition.
- **Finish the whole scope**: Check `docs/CODEBASE_MAP.md` and callers before editing; fix root causes once in shared code and keep `0` `ruff`/`pyright` errors.
- **Test non-trivial logic**: Map happy, unhappy, and edge paths first; ask on ambiguous behavior, write failing tests before implementing, and comment only *why* in one line.
- **Never cut**: Trust-boundary validation, explicit error handling (no silent `except Exception: pass`), security/sandbox invariants, or anything the user asked for.

## Verification Servers & Sandbox
- `quartz web` is blocked by the host bridge and the long-lived instance on 8765 is token-gated: start your own `--no-auth` loopback instance on a free port and kill it when done. Full recipe in `quartz-visual-verify`.
- Project helpers (`.quartz/helpers.py`, e.g. `verify()`) and `.quartz/mcp.json` load **only for a trusted project**; the host forwards that decision via `QUARTZ_TRUSTED_PROJECT`. If a helper is missing, run `/helpers` instead of assuming it does not exist.

## Security & Environment
- Never commit secrets; load via env vars or secret loaders.
- If `pyproject.toml` / entry points change: `uv tool install --editable . --force`.
- Run `uv run pytest` before and after major changes.
