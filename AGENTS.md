# Agent Guidelines & Development Workflow

## Operating Model & Identity
- **User (Daniel Wijaya)** directs vision, requirements, architecture, and approvals; does not write code or run Git/GitHub commands.
- **AI Agent** owns implementation, unit tests (`tests/`), Git, CI checks, and releases.
- **Single-contributor repo**: commit directly to `main`. No pull requests, no review step, no branch protection.
- **Repo**: `danielwijaya93/quartz` | **PyPI**: `quartz-agent` | **CLI**: `quartz` (`uv tool install --editable .`) | **Default branch**: `main` | **Git Author**: `User <37643906+danielwijaya93@users.noreply.github.com>`

## Workflow
- Work on `main`. Make one coherent commit per change and push when the checks pass.
- `main` is expected to be green: run `verify(gen_index=True)` (ruff over `src tests scripts`, ty, pytest, symbol-index check) before every push. It only reports index drift; regenerate with `uv run python scripts/gen_index.py`.
- CI repeats those checks on a clean machine for every push to `main`.
- Tag releases from `main` after `scripts/bump_version.py`.

## Engineering Standards
- **Smallest complete change**: Reuse existing helpers, layers (`core/`), and conventions (`asyncio`, SQLite WAL); skip unrequested abstractions, wrappers, or boilerplate. Deletion beats addition.
- **Finish the whole scope**: Check `docs/CODEBASE_MAP.md` and callers before editing; fix root causes once in shared code and keep `0` `ruff`/`ty` errors.
- **Test non-trivial logic**: Map happy, unhappy, and edge paths first; ask on ambiguous behavior, write failing tests before implementing, and comment only *why* in one line.
- **Never cut**: Trust-boundary validation, explicit error handling (no silent `except Exception: pass`), or anything the user asked for.

## Verification
- Quartz is a terminal-only product: verify changes with the TUI (`quartz`), headless mode (`quartz -p`), and `uv run pytest`.
- Project helpers (`.quartz/helpers.py`, e.g. `verify()`) and `.quartz/mcp.json` load automatically from the working directory. If a helper is missing, run `/helpers` instead of assuming it does not exist.

## Security & Environment
- Never commit secrets; load via env vars or secret loaders.
- If `pyproject.toml` / entry points change: `uv tool install --editable . --force`.
- Run `uv run pytest` before and after major changes.
