"""Versioned, atomic SQLite schema migrations for Quartz."""

from __future__ import annotations

import contextlib
import dataclasses
import sqlite3
import time
from collections.abc import Callable, Sequence

from quartz.storage.errors import MigrationError

__all__ = [
    "CORE_MIGRATIONS",
    "Migration",
    "apply_migrations",
    "current_schema_version",
    "validate_migrations",
]

MigrationStep = str | Callable[[sqlite3.Connection], None]

CURRENT_SCHEMA_VERSION = 14


@dataclasses.dataclass(frozen=True)
class Migration:
    """One forward schema migration."""

    version: int
    name: str
    up: MigrationStep


_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions_index (
        session_id TEXT PRIMARY KEY,
        cwd TEXT NOT NULL,
        origin TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        name TEXT NOT NULL DEFAULT '',
        has_messages INTEGER NOT NULL DEFAULT 0,
        message_count INTEGER NOT NULL DEFAULT 0,
        last_user_preview TEXT NOT NULL DEFAULT '',
        content_chars INTEGER NOT NULL DEFAULT 0,
        inode INTEGER NOT NULL DEFAULT 0,
        mtime_ns INTEGER NOT NULL DEFAULT 0,
        file_size INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions_index (updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_cwd_updated ON sessions_index (cwd, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_cwd_name_updated ON sessions_index (cwd, name, updated_at DESC)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS sessions_fts USING fts5(
        session_id UNINDEXED,
        title,
        content,
        tokenize='unicode61'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS usage_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        session_id TEXT,
        run_id TEXT,
        provider TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        cache_read_tokens INTEGER NOT NULL DEFAULT 0,
        cache_write_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL NOT NULL DEFAULT 0.0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_usage_events_ts ON usage_events (ts DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_session_ts ON usage_events (session_id, ts DESC)",
)

_LEGACY_TABLES_TO_DROP: tuple[str, ...] = (
    "bot_group_messages",
    "bot_group_members",
    "bot_groups",
    "bot_wakeup_runs",
    "bot_approvals",
    "bot_threads",
    "bot_secrets",
    "bot_snapshots",
    "bot_specs",
    "bot_deleted",
    "bot_runs",
    "bot_queue",
    "bot_state",
    "bots",
    "push_subscriptions",
    "push_config",
    "sidebar_state",
    "attached_files",
    "audit_log",
)


def _apply_v11_schema(conn: sqlite3.Connection) -> None:
    """Create the consolidated v11 schema or idempotently upgrade any older (< v11) DB."""
    # Ensure core tables exist first (no-op if upgrading an older DB).
    for stmt in _SCHEMA_STATEMENTS[:2]:
        conn.execute(stmt)

    # Upgrade older sessions_index tables that predate v3/v5 columns.
    session_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(sessions_index)").fetchall()}
    for col, ddl in (
        ("name", "TEXT NOT NULL DEFAULT ''"),
        ("message_count", "INTEGER NOT NULL DEFAULT 0"),
        ("last_user_preview", "TEXT NOT NULL DEFAULT ''"),
        ("content_chars", "INTEGER NOT NULL DEFAULT 0"),
        ("inode", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in session_cols:
            conn.execute(f"ALTER TABLE sessions_index ADD COLUMN {col} {ddl}")

    for stmt in _SCHEMA_STATEMENTS[2:]:
        conn.execute(stmt)

    # Drop legacy bot_id column from pre-v9 usage_events if present.
    usage_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(usage_events)").fetchall()}
    if "bot_id" in usage_cols:
        conn.execute("DROP INDEX IF EXISTS idx_usage_events_bot_ts")
        conn.execute("ALTER TABLE usage_events DROP COLUMN bot_id")

    # Drop any legacy tables from pre-v11 databases.
    for table in _LEGACY_TABLES_TO_DROP:
        conn.execute(f"DROP TABLE IF EXISTS {table}")


_V12_INDEX_STATEMENTS: tuple[str, ...] = (
    # Covering indexes for usage_events aggregations (get_session_usage_summary,
    # get_usage_summary, get_usage_by_model) to avoid table lookups and GROUP BY temp B-trees.
    "CREATE INDEX IF NOT EXISTS idx_usage_events_session_cover ON usage_events (session_id, cost_usd, input_tokens, output_tokens, cache_read_tokens)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_ts_cover ON usage_events (ts, cost_usd, input_tokens, output_tokens, cache_read_tokens)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_provider_model_cover ON usage_events (provider, model, ts, cost_usd, input_tokens, output_tokens, cache_read_tokens)",
    # Covering & composite indexes for sessions_index (refresh_dirty_fts, list_all,
    # list_for_cwd, resolve_by_name) to avoid full-table scans and ORDER BY temp B-trees.
    "CREATE INDEX IF NOT EXISTS idx_sessions_content_chars ON sessions_index (content_chars, session_id)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_has_msg_updated ON sessions_index (has_messages, updated_at DESC, session_id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_has_msg_cwd_updated ON sessions_index (has_messages, cwd, updated_at DESC, session_id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_has_msg_cwd_name_updated ON sessions_index (has_messages, cwd, name, updated_at DESC, session_id DESC)",
)


def _apply_v12_indexes(conn: sqlite3.Connection) -> None:
    """Add covering and composite indexes for usage_events and sessions_index queries."""
    for stmt in _V12_INDEX_STATEMENTS:
        conn.execute(stmt)


_V13_STATEMENTS: tuple[str, ...] = (
    # Drop superseded indexes made redundant by v12 composite/covering indexes.
    "DROP INDEX IF EXISTS idx_sessions_updated",
    "DROP INDEX IF EXISTS idx_sessions_cwd_updated",
    "DROP INDEX IF EXISTS idx_sessions_cwd_name_updated",
    "DROP INDEX IF EXISTS idx_usage_events_session_ts",
    # Widen covering indexes to include provider and model so GROUP BY queries stay index-only.
    "DROP INDEX IF EXISTS idx_usage_events_session_cover",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_session_cover ON usage_events (session_id, provider, model, cost_usd, input_tokens, output_tokens, cache_read_tokens)",
    "DROP INDEX IF EXISTS idx_usage_events_ts_cover",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_ts_cover ON usage_events (ts, provider, model, cost_usd, input_tokens, output_tokens, cache_read_tokens)",
)


def _apply_v13_indexes(conn: sqlite3.Connection) -> None:
    """Drop unused indexes and widen usage_events covering indexes to include provider/model."""
    for stmt in _V13_STATEMENTS:
        conn.execute(stmt)


def _apply_v14_reindex_sessions(conn: sqlite3.Connection) -> None:
    """Invalidate cached file stats so the next index sync fully re-parses every
    session log once. The re-parse backfills `origin="channel"` for legacy
    channel-driven sessions (never stamped at creation) so terminal
    resume-latest can exclude them."""
    conn.execute("UPDATE sessions_index SET mtime_ns = -1, file_size = -1")


CORE_MIGRATIONS: tuple[Migration, ...] = (
    Migration(version=11, name="consolidated_core_schema_v11", up=_apply_v11_schema),
    Migration(
        version=12,
        name="add_usage_and_session_covering_indexes_v12",
        up=_apply_v12_indexes,
    ),
    Migration(
        version=13,
        name="drop_unused_and_widen_usage_covering_indexes_v13",
        up=_apply_v13_indexes,
    ),
    Migration(
        version=CURRENT_SCHEMA_VERSION,
        name="invalidate_session_index_for_origin_backfill_v14",
        up=_apply_v14_reindex_sessions,
    ),
)


def validate_migrations(migrations: Sequence[Migration]) -> None:
    """Validate that migration versions are positive and strictly increasing."""
    prev = 0
    for mig in migrations:
        if mig.version <= prev:
            raise MigrationError(
                f"Migration versions must be positive and strictly increasing "
                f"(got {mig.version} after {prev} for {mig.name!r})"
            )
        if not mig.name.strip():
            raise MigrationError(f"Migration {mig.version} must have a non-empty name")
        prev = mig.version


def _ensure_migrations_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at REAL NOT NULL
        )
        """
    )


def current_schema_version(conn: sqlite3.Connection) -> int:
    """Return the highest applied migration version, or 0 if none exist."""
    row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
    return int(row[0]) if row is not None else 0


def _split_sql_statements(sql: str) -> list[str]:
    """Split a SQL script into individual statements without triggering executescript's implicit COMMIT."""
    statements: list[str] = []
    buf: list[str] = []
    for line in sql.splitlines(keepends=True):
        buf.append(line)
        chunk = "".join(buf)
        if sqlite3.complete_statement(chunk):
            stripped = chunk.strip()
            if stripped:
                statements.append(stripped)
            buf.clear()
    remainder = "".join(buf).strip()
    if remainder:
        statements.append(remainder)
    return statements


def _run_migration_step(conn: sqlite3.Connection, step: MigrationStep) -> None:
    if callable(step):
        step(conn)
        return
    for stmt in _split_sql_statements(step):
        conn.execute(stmt)


def apply_migrations(
    conn: sqlite3.Connection,
    migrations: Sequence[Migration] = CORE_MIGRATIONS,
) -> int:
    """Apply all pending migrations atomically and return the resulting schema version.

    Expects ``conn`` to be opened with ``isolation_level=None`` (autocommit) so
    each migration runs inside an explicit ``BEGIN IMMEDIATE`` transaction.
    """
    validate_migrations(migrations)
    max_known = migrations[-1].version if migrations else 0
    # Fast-path read check avoids taking a write lock on every DB open once up to date.
    try:
        cur = current_schema_version(conn)
        if cur == max_known:
            return cur
        if cur > max_known:
            raise MigrationError(
                f"Database schema version {cur} is newer than supported version {max_known}; "
                "upgrade Quartz before opening this database."
            )
    except sqlite3.OperationalError:
        pass

    conn.execute("BEGIN IMMEDIATE")
    try:
        _ensure_migrations_table(conn)
        applied_rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
        applied = {int(r[0]) for r in applied_rows}
        db_version = max(applied, default=0)
        if db_version > max_known:
            raise MigrationError(
                f"Database schema version {db_version} is newer than supported version {max_known}; "
                "upgrade Quartz before opening this database."
            )
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")

    for mig in migrations:
        if mig.version in applied:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Re-check inside the write lock in case another process migrated concurrently.
            exists = conn.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (mig.version,)).fetchone()
            if exists is None:
                _run_migration_step(conn, mig.up)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (mig.version, mig.name, time.time()),
                )
        except BaseException as exc:
            if conn.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
            if isinstance(exc, MigrationError) or not isinstance(exc, Exception):
                raise
            raise MigrationError(f"Migration v{mig.version} ({mig.name}) failed: {exc}") from exc
        else:
            conn.execute("COMMIT")
            db_version = max(db_version, mig.version)

    return db_version
