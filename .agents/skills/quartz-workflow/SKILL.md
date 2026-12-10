---
name: quartz-workflow
description: Quartz verification, commit, version bump, and release workflow for this single-contributor repo. Load before committing, releasing, or changing project tooling.
---

# Quartz Workflow

This is a single-contributor repo. Commit directly to `main`. There are no feature branches, pull requests, or review steps.

1. **Implement & verify**: Write typed code and unit tests in `tests/`. Before every commit run `await verify(gen_index=True)` (project helper in `.quartz/helpers.py`: ruff, ty, pytest, symbol index), or run the pieces:
   - `uv run ruff check src tests scripts`
   - `uv run ty check src/quartz`
   - `uv run pytest`
   - `uv run python scripts/gen_index.py` (regenerates the index; `verify(gen_index=True)` only checks it)
2. **Commit**: Conventional Commits (`feat:`, `fix:`, `perf:`, `refactor:`, `chore:`, `docs:`, `test:`). Mark breaking changes with `!` after the type.
3. **Version**: For `feat`/`fix`/`perf`/`refactor`, bump with `uv run python scripts/bump_version.py <X.Y.Z>` (minor for `feat`, patch otherwise). Skip for `chore`/`docs`/`test`.
4. **Push**: `git push origin main`. CI repeats ruff, ty, pytest, and the symbol-index check on every push to `main`.
5. **Tooling changes**: If `pyproject.toml` or entry points change, reinstall the CLI with `uv tool install --editable . --force`.
6. **Publishing**: `bump_version.py` updates `pyproject.toml` and `uv.lock`. Creating and pushing a matching `vX.Y.Z` tag (`git tag vX.Y.Z && git push origin vX.Y.Z`) triggers `.github/workflows/release.yml`, which verifies, publishes `quartz-agent` to PyPI via Trusted Publishing, builds the Android release APK, and creates the GitHub Release.
