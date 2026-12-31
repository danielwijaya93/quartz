# Agent Guidelines & Development Workflow

## Identity
- **Repo**: `danielwijaya93/quartz` | **PyPI**: `quartz-agent` | **CLI**: `quartz` (`uv tool install --editable .`)
- **Git Author**: configured locally via git config; do not record personal email addresses in this repo.

## Workflow
- Always work on a branch off `main` — never commit directly to `main`. One coherent commit per change.
- Merge to `main` only after the change is approved and the gate passes; push after merging. Workers never merge or push.
- Green gate before merge/push: `uv run ruff check src tests scripts && uv run ruff format --check src tests scripts && uv run python scripts/gen_index.py --check && uv run ty check src/quartz && uv run pytest -q --tb=short && test -z "$(gofmt -l cmd internal)" && go vet ./... && go test -race ./...`. If the index check drifts, regenerate with `uv run python scripts/gen_index.py` and amend.
- If `pyproject.toml` / entry points change: `uv tool install --editable . --force`.
- Tag releases from `main` after `scripts/bump_version.py`.
- If the user invokes `/quartz-swarm` or asks for a parallel multi-worker run, the quartz-swarm skill supersedes this section — follow it, importing the green gate above into worker briefs and integration.

## Security
- Never commit secrets; load via env vars or secret loaders.
- Run `uv run pytest` before and after major changes.

## Deploy
- **Build**: `make build` -> `dist/quartz-go`; if Python entrypoints/deps in `pyproject.toml` changed, also `uv tool install --editable . --force`.
- **Install**: atomically install `dist/quartz-go` -> `/usr/local/bin/quartz-go` (`0755`, root-owned — use `quartz-go sudo req`).
- **Services (scoped to changed packages)**:
  - `internal/sudo/` -> system `quartz-sudo-broker.service`, `quartz-sudo-web.service` (via `quartz-go sudo req`).
  - `internal/mailboxproxy/` -> system `quartz-proxy-quartz.service`, `quartz-proxy-agy.service` (via `quartz-go sudo req`).
  - `cmd/quartz/`, `internal/channels/`, `internal/jmap/`, `internal/acp/`, `src/quartz/acp_server.py` -> user `quartz-channel-email.service`, `quartz-channel-agy.service` (apply self-restart guard for whichever unit hosts the current turn).
- **Health check**: `quartz-go --version`, `systemctl --user is-active quartz-channel-email.service`, `quartz channel doctor`, and (if sudo restarted) `quartz-go sudo doctor`.
- **Fleet (`--fleet`)**: delegate remote machines to `~/.agents/skills/update-quartz/scripts/update_quartz.py`.
