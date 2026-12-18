# ADR 0003: Embedded SQLite WAL for Operational State

- **Status**: Accepted

## Context

Quartz tracks operational metadata across concurrent CLI sessions, headless subagent workers, and the `quartz serve` server:
- **Session index & search**: scanning and parsing every JSONL session log on startup or search does not scale.
- **Usage & cost telemetry**: recording per-turn token counts and USD costs across processes requires safe concurrent writes and fast aggregation queries.

A client-server database would add operational overhead for a local CLI tool, while flat JSON files are vulnerable to lost updates and poor query performance under multi-process access.

## Decision

Use Python's built-in `sqlite3` in Write-Ahead Logging (WAL) mode via `QuartzDB` (`src/quartz/storage/db.py`), stored by default at `~/.quartz/quartz.db` (overridable via `QUARTZ_DB_PATH`):
- **Concurrency safety**: allocate connections lazily per thread (reaping dead-thread connections), enable `PRAGMA journal_mode = WAL`, `PRAGMA synchronous = NORMAL`, and `PRAGMA busy_timeout = 5000`, and use `isolation_level=None` with explicit `BEGIN IMMEDIATE` write transactions to avoid deferred-upgrade `SQLITE_BUSY` deadlocks.
- **Versioned migrations**: forward-only atomic schema migrations live in `src/quartz/storage/migrations.py`, managing `meta`, `sessions_index`, `sessions_fts` (FTS5 full-text search), and `usage_events`.
- **Security & layering**: enforce `0o700` directory and `0o600` database/WAL/SHM file permissions; keep `src/quartz/storage/` at the bottom of the import DAG with zero upward dependencies (enforced by `tests/core/test_architecture.py`).

## Consequences

- **Zero external dependencies** and single-file local storage that handles concurrent readers and writers across processes.
- **Fast search & reporting**: FTS5 (`sessions_fts`) backs instant session search (`src/quartz/core/session_index.py`), while `src/quartz/storage/usage.py` supports indexed cost/token aggregation without scanning logs.
- **Trade-off**: JSONL session logs remain the source of truth for full transcripts; `sessions_index` is a write-through/reconciled index that must stay in sync with on-disk files.
