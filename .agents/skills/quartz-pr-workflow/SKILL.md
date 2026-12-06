---
name: quartz-pr-workflow
description: Quartz branch, verification, version bump, PR, merge, and Android APK release workflow. Load before committing, opening a PR, merging, or releasing changes in this repo.
---

# Quartz PR & Release Workflow

1. **Branch**: `git checkout main && git pull && git checkout -b <type>/<short-description>` (`feat/`, `fix/`, `perf/`, `refactor/`, `chore/`).
2. **Implement & Verify**: Write typed code + unit tests in `tests/`. Before committing, run `await verify("auto", gen_index=True)` (project helper in `.quartz/helpers.py` running `ruff`, `pyright`, `pytest`, and `webapp` verify in parallel), or run individually:
   - `uv run ruff check src tests`
   - `uv run pyright`
   - `uv run pytest`
   - `cd webapp && npm run verify` (whenever `webapp/` changed)
   - `uv run python scripts/gen_index.py` (refresh `docs/SYMBOL_INDEX.md` when symbols/files change)
3. **Visual Verification (Mandatory for features & user-facing fixes)**: For any `webapp/` change or user-facing web/API flow (skip pure docs or internal refactors), load `quartz-visual-verify` and complete browser verification with screenshot proof before merging.
4. **Version & Commit**: For `feat/`, `fix/`, `perf/`, `refactor/`, bump version via `uv run python scripts/bump_version.py <X.Y.Z>` (minor for `feat`, patch for `fix`/`perf`/`refactor`; skip for `chore/` or docs). Use Conventional Commits (`feat: ...`, `fix: ...`, `perf: ...`, `refactor: ...`).
5. **PR**: `git push -u origin <branch>` -> `gh pr create --title "..." --body "..."` (GitHub CI runs on `main` after merge).
6. **Merge & Post-merge**: Merge once local verification and visual verification are clean: `gh pr merge --squash --delete-branch && git checkout main && git pull`.
   - If `webapp/` changed: `cd webapp && npm run build && npm run android:apk`; attach `webapp/android/app/build/outputs/apk/debug/quartz-v*.apk` using `attach_file(...)`. (Capacitor bundles `webapp/dist` inside the APK, so frontend changes require rebuilding and reinstalling the APK.)
   - `quartz-web` runs with `--reload` (smart hot reload on `src/quartz/` changes once idle) — no manual `systemctl --user restart quartz-web` needed unless `pyproject.toml`/dependencies change.
- **Docs-only fast track**: Direct commits + push to `main` are allowed for `AGENTS.md` / `README.md` / prompt templates / `.agents/skills/`.
