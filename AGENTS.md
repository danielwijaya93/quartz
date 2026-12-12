# Agent Guidelines & Development Workflow

## Operating Model & Identity
- **Single-contributor repo**: commit directly to `main`. No pull requests, no review step, no branch protection.
- **Repo**: `danielwijaya93/quartz` | **PyPI**: `quartz-agent` | **CLI**: `quartz` (`uv tool install --editable .`) | **Default branch**: `main` | **Git Author**: `User <37643906+danielwijaya93@users.noreply.github.com>`

## Workflow
- Work on `main`. Make one coherent commit per change and push when the checks pass.
- `main` is expected to be green: run `verify(gen_index=True)` (ruff over `src tests scripts`, ty, pytest, symbol-index check) before every push. It only reports index drift; regenerate with `uv run python scripts/gen_index.py`.
- CI repeats those checks on a clean machine for every push to `main`.
- Tag releases from `main` after `scripts/bump_version.py`.
- Parallel workers: use one git worktree per worker branch off `main`.
- Make the brief self-contained. Store it in a prompt file. Launch it from the main session with `bash()` running `python -m quartz -p "$(cat <prompt-file>)" --cwd .` in the worktree. Check `python -m quartz -h` for current provider choices. Do not hardcode provider names from memory.
- Do not poll workers. Wait for `[bash-done]`/`[bash-status]` events.
- The worker makes one commit on its branch. It never pushes. It never merges. It stops at lint/typecheck/tests. The main session reviews the diff and reruns tests before merge.

## Security & Environment
- Never commit secrets; load via env vars or secret loaders.
- If `pyproject.toml` / entry points change: `uv tool install --editable . --force`.
- Run `uv run pytest` before and after major changes.
