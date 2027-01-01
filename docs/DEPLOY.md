# Deploy runbook

Load this file only when building, installing, restarting services, or deploying to a fleet. `AGENTS.md` keeps the short pointer.

## Build
- `make build` -> `dist/quartz-go`; if Python entrypoints/deps in `pyproject.toml` changed, also `uv tool install --editable . --force`.

## Install
- Atomically install `dist/quartz-go` -> `/usr/local/bin/quartz-go` (`0755`, root-owned — use `quartz-go sudo req`).

## Services (scoped to changed packages)
- `internal/sudo/` -> system `quartz-sudo-broker.service`, `quartz-sudo-web.service` (via `quartz-go sudo req`).
- `internal/mailboxproxy/` -> system `quartz-proxy-quartz.service`, `quartz-proxy-agy.service` (via `quartz-go sudo req`).
- `cmd/quartz/`, `internal/channels/`, `internal/jmap/`, `internal/acp/`, `src/quartz/acp_server.py` -> user `quartz-channel-email.service`, `quartz-channel-agy.service` (apply self-restart guard for whichever unit hosts the current turn).

## Health check
- `quartz-go --version`, `systemctl --user is-active quartz-channel-email.service`, `quartz channel doctor`, and (if sudo restarted) `quartz-go sudo doctor`.

## Fleet (`--fleet`)
- Delegate remote machines to `~/.agents/skills/update-quartz/scripts/update_quartz.py`.
