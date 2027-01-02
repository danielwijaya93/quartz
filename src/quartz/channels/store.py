"""SQLite persistence store for channel thread mappings, idempotency, and rate limiting."""

from __future__ import annotations

import dataclasses
import datetime
import sqlite3
import threading
import time
from collections.abc import Sequence
from pathlib import Path

__all__ = ["DEFAULT_STORE_PATH", "ChannelStore", "ThreadRecord"]

DEFAULT_STORE_PATH = Path.home() / ".quartz" / "channels" / "state.db"
_OUTBOX_RETENTION_S = 7.0 * 86400.0
_OUTBOX_PRUNE_INTERVAL_S = 3600.0
_IN_CLAUSE_BATCH = 500

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS threads (
    channel TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    last_message_id TEXT,
    last_sender TEXT,
    status TEXT NOT NULL DEFAULT 'idle',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel, thread_id)
);

CREATE TABLE IF NOT EXISTS channel_meta (
    channel TEXT PRIMARY KEY,
    initialized_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inbound_messages (
    channel TEXT NOT NULL,
    message_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    status TEXT NOT NULL,
    received_at TEXT NOT NULL,
    processed_at TEXT,
    PRIMARY KEY (channel, message_id)
);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    in_reply_to TEXT,
    provider_message_id TEXT,
    sent_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_outbox_window
    ON outbox (channel, thread_id, sent_at);

CREATE INDEX IF NOT EXISTS idx_threads_channel_session
    ON threads (channel, session_id);

CREATE INDEX IF NOT EXISTS idx_threads_session_updated
    ON threads (session_id, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_inbound_channel_status
    ON inbound_messages (channel, status);
"""


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


@dataclasses.dataclass(frozen=True, slots=True)
class ThreadRecord:
    """Persisted mapping between a remote channel thread and a local Quartz session."""

    channel: str
    thread_id: str
    session_id: str
    subject: str
    last_message_id: str | None
    status: str
    created_at: str
    updated_at: str
    last_sender: str | None = None


def _row_to_thread(row: sqlite3.Row) -> ThreadRecord:
    return ThreadRecord(
        channel=str(row["channel"]),
        thread_id=str(row["thread_id"]),
        session_id=str(row["session_id"]),
        subject=str(row["subject"]),
        last_message_id=row["last_message_id"],
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        last_sender=row["last_sender"],
    )


class ChannelStore:
    """Thread-safe SQLite store backing channel gateway state."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.path = (db_path or DEFAULT_STORE_PATH).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._last_outbox_prune_mono = 0.0
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA_SQL)
            cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(threads)").fetchall()}
            if "last_sender" not in cols:
                self._conn.execute("ALTER TABLE threads ADD COLUMN last_sender TEXT")
            self._conn.commit()

    def is_channel_initialized(self, channel: str) -> bool:
        """Return True if *channel* has completed its initial baseline sync."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM channel_meta WHERE channel = ?",
                (channel,),
            ).fetchone()
        return row is not None

    def mark_channel_initialized(self, channel: str) -> None:
        """Record that *channel* has completed its initial baseline sync."""
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO channel_meta (channel, initialized_at)
                VALUES (?, ?)
                """,
                (channel, now),
            )
            self._conn.commit()

    def get_thread(self, channel: str, thread_id: str) -> ThreadRecord | None:
        """Fetch a thread record by ``(channel, thread_id)``, or ``None``."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT channel, thread_id, session_id, subject, last_message_id,
                       last_sender, status, created_at, updated_at
                FROM threads
                WHERE channel = ? AND thread_id = ?
                """,
                (channel, thread_id),
            ).fetchone()
        return _row_to_thread(row) if row is not None else None

    def get_thread_by_session_id(self, session_id: str) -> ThreadRecord | None:
        """Fetch a thread record by its linked Quartz *session_id*, or ``None``."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT channel, thread_id, session_id, subject, last_message_id,
                       last_sender, status, created_at, updated_at
                FROM threads
                WHERE session_id = ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (session_id,),
            ).fetchone()
        return _row_to_thread(row) if row is not None else None

    def upsert_thread(
        self,
        channel: str,
        thread_id: str,
        session_id: str,
        subject: str,
        *,
        last_message_id: str | None = None,
        last_sender: str | None = None,
        status: str = "idle",
    ) -> ThreadRecord:
        """Insert or update a channel thread mapping and return the stored record."""
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO threads (
                    channel, thread_id, session_id, subject, last_message_id,
                    last_sender, status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel, thread_id) DO UPDATE SET
                    session_id = excluded.session_id,
                    subject = excluded.subject,
                    last_message_id = COALESCE(excluded.last_message_id, threads.last_message_id),
                    last_sender = COALESCE(excluded.last_sender, threads.last_sender),
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (channel, thread_id, session_id, subject, last_message_id, last_sender, status, now, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                """
                SELECT channel, thread_id, session_id, subject, last_message_id,
                       last_sender, status, created_at, updated_at
                FROM threads
                WHERE channel = ? AND thread_id = ?
                """,
                (channel, thread_id),
            ).fetchone()
        assert row is not None
        return _row_to_thread(row)

    def set_thread_status(
        self,
        channel: str,
        thread_id: str,
        status: str,
        *,
        last_message_id: str | None = None,
        last_sender: str | None = None,
    ) -> None:
        """Update a thread's status and optionally its latest message ID and sender."""
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE threads
                SET status = ?,
                    last_message_id = COALESCE(?, last_message_id),
                    last_sender = COALESCE(?, last_sender),
                    updated_at = ?
                WHERE channel = ? AND thread_id = ?
                """,
                (status, last_message_id, last_sender, now, channel, thread_id),
            )
            self._conn.commit()

    def reset_stale_working_threads(self, channel: str) -> int:
        """Reset threads left in ``'working'`` status back to ``'idle'`` on startup."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE threads
                SET status = 'idle', updated_at = ?
                WHERE channel = ? AND status = 'working'
                """,
                (now, channel),
            )
            self._conn.commit()
            return cur.rowcount

    def list_threads(self, channel: str | None = None, limit: int = 50) -> list[ThreadRecord]:
        """Return recently updated threads, optionally filtered by *channel*."""
        with self._lock:
            if channel is None:
                rows = self._conn.execute(
                    """
                    SELECT channel, thread_id, session_id, subject, last_message_id,
                           last_sender, status, created_at, updated_at
                    FROM threads
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT channel, thread_id, session_id, subject, last_message_id,
                           last_sender, status, created_at, updated_at
                    FROM threads
                    WHERE channel = ?
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (channel, limit),
                ).fetchall()
        return [_row_to_thread(r) for r in rows]

    def claim_inbound(
        self,
        channel: str,
        message_id: str,
        thread_id: str,
        sender: str,
        *,
        status: str = "queued",
    ) -> bool:
        """Atomically claim an inbound message ID; return True only on first insert."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO inbound_messages (
                    channel, message_id, thread_id, sender, status, received_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (channel, message_id, thread_id, sender, status, now),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def reset_queued_inbound(self, channel: str) -> int:
        """Delete ``'queued'`` inbound rows for *channel* so crash-interrupted messages replay."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM inbound_messages WHERE channel = ? AND status = 'queued'",
                (channel,),
            )
            self._conn.commit()
            return cur.rowcount

    def is_inbound_known(self, channel: str, message_id: str) -> bool:
        """Return True if *(channel, message_id)* already exists in ``inbound_messages``."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM inbound_messages WHERE channel = ? AND message_id = ?",
                (channel, message_id),
            ).fetchone()
        return row is not None

    def filter_unknown_inbound(self, channel: str, message_ids: Sequence[str]) -> list[str]:
        """Return the subset of *message_ids* not yet recorded for *channel* using batched IN queries."""
        if not message_ids:
            return []
        known: set[str] = set()
        with self._lock:
            for start in range(0, len(message_ids), _IN_CLAUSE_BATCH):
                batch = list(message_ids[start : start + _IN_CLAUSE_BATCH])
                placeholders = ",".join("?" for _ in batch)
                rows = self._conn.execute(
                    f"SELECT message_id FROM inbound_messages WHERE channel = ? AND message_id IN ({placeholders})",
                    (channel, *batch),
                ).fetchall()
                known.update(str(r["message_id"]) for r in rows)
        return [mid for mid in message_ids if mid not in known]

    def update_inbound_status(self, channel: str, message_id: str, status: str) -> None:
        """Update the processing status of a claimed inbound message."""
        processed_at = _utc_now_iso() if status in ("processed", "error") else None
        with self._lock:
            self._conn.execute(
                """
                UPDATE inbound_messages
                SET status = ?,
                    processed_at = COALESCE(?, processed_at)
                WHERE channel = ? AND message_id = ?
                """,
                (status, processed_at, channel, message_id),
            )
            self._conn.commit()

    def prune_old_outbox(self, *, max_age_s: float = _OUTBOX_RETENTION_S, now: float | None = None) -> int:
        """Delete ``outbox`` rows older than *max_age_s* seconds and return deleted row count."""
        cutoff = (time.time() if now is None else now) - max_age_s
        with self._lock:
            cur = self._conn.execute("DELETE FROM outbox WHERE sent_at < ?", (cutoff,))
            self._conn.commit()
            self._last_outbox_prune_mono = time.monotonic()
            return cur.rowcount

    def _maybe_prune_outbox_locked(self, now_wall: float) -> None:
        now_mono = time.monotonic()
        if (now_mono - self._last_outbox_prune_mono) < _OUTBOX_PRUNE_INTERVAL_S:
            return
        self._conn.execute("DELETE FROM outbox WHERE sent_at < ?", (now_wall - _OUTBOX_RETENTION_S,))
        self._last_outbox_prune_mono = now_mono

    def record_outbound(
        self,
        channel: str,
        thread_id: str,
        in_reply_to: str | None,
        provider_message_id: str | None = None,
        *,
        sent_at: float | None = None,
    ) -> None:
        """Record a sent outbound reply for rate-limit accounting."""
        ts = time.time() if sent_at is None else sent_at
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO outbox (channel, thread_id, in_reply_to, provider_message_id, sent_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (channel, thread_id, in_reply_to, provider_message_id, ts),
            )
            if sent_at is None:
                self._maybe_prune_outbox_locked(ts)
            self._conn.commit()

    def bind_outbound_thread(
        self,
        channel: str,
        thread_id: str,
        session_id: str,
        subject: str,
        *,
        recipient: str,
        message_id: str | None = None,
        sent_at: float | None = None,
    ) -> ThreadRecord:
        """Bind a newly initiated outbound thread to *session_id* and log it in ``outbox``.

        Upserts the ``threads`` row with ``status='idle'`` so a subsequent inbound reply on
        *thread_id* resumes *session_id* seamlessly in :class:`ChannelGateway`, and records an
        ``outbox`` row so rate-limit accounting stays consistent.
        """
        now = _utc_now_iso()
        ts = time.time() if sent_at is None else sent_at
        normalized_recipient = recipient.strip().lower() or None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO threads (
                    channel, thread_id, session_id, subject, last_message_id,
                    last_sender, status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'idle', ?, ?)
                ON CONFLICT(channel, thread_id) DO UPDATE SET
                    session_id = excluded.session_id,
                    subject = excluded.subject,
                    last_message_id = COALESCE(excluded.last_message_id, threads.last_message_id),
                    last_sender = COALESCE(excluded.last_sender, threads.last_sender),
                    status = 'idle',
                    updated_at = excluded.updated_at
                """,
                (channel, thread_id, session_id, subject, message_id, normalized_recipient, now, now),
            )
            self._conn.execute(
                """
                INSERT INTO outbox (channel, thread_id, in_reply_to, provider_message_id, sent_at)
                VALUES (?, ?, NULL, ?, ?)
                """,
                (channel, thread_id, message_id, ts),
            )
            self._conn.commit()
            row = self._conn.execute(
                """
                SELECT channel, thread_id, session_id, subject, last_message_id,
                       last_sender, status, created_at, updated_at
                FROM threads
                WHERE channel = ? AND thread_id = ?
                """,
                (channel, thread_id),
            ).fetchone()
        assert row is not None
        return _row_to_thread(row)

    def count_recent_outbound(
        self,
        channel: str,
        thread_id: str,
        *,
        window_s: float = 3600.0,
        now: float | None = None,
    ) -> int:
        """Count outbound replies sent in *thread_id* during the trailing *window_s* seconds."""
        cutoff = (time.time() if now is None else now) - window_s
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM outbox
                WHERE channel = ? AND thread_id = ? AND sent_at >= ?
                """,
                (channel, thread_id, cutoff),
            ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()
