# Agent Guidelines & Development Workflow

## Operating Model & Identity
- **Single-contributor repo**: commit directly to `main`. No pull requests, no review step, no branch protection.
- **Repo**: `danielwijaya93/quartz` | **PyPI**: `quartz-agent` | **CLI**: `quartz` (`uv tool install --editable .`) | **Default branch**: `main` | **Git Author**: `User <37643906+danielwijaya93@users.noreply.github.com>`

## Workflow
- Work on `main`. Make one coherent commit per change and push when the checks pass.
- `main` is expected to be green: run `verify(gen_index=True)` (ruff over `src tests scripts`, ty, pytest, symbol-index check) before every push. It only reports index drift; regenerate with `uv run python scripts/gen_index.py`.
- CI repeats those checks on a clean machine for every push to `main`.
- Tag releases from `main` after `scripts/bump_version.py`.

## Security & Environment
- Never commit secrets; load via env vars or secret loaders.
- If `pyproject.toml` / entry points change: `uv tool install --editable . --force`.
- Run `uv run pytest` before and after major changes.
