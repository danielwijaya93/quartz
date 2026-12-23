"""SQLite persistence store for channel thread mappings, idempotency, and rate limiting."""

from __future__ import annotations

import dataclasses
import datetime
import sqlite3
import threading
import time
from pathlib import Path

__all__ = ["DEFAULT_STORE_PATH", "ChannelStore", "ThreadRecord"]

DEFAULT_STORE_PATH = Path.home() / ".quartz" / "channels" / "state.db"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS threads (
    channel TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    last_message_id TEXT,
    status TEXT NOT NULL DEFAULT 'idle',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel, thread_id)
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
    )


class ChannelStore:
    """Thread-safe SQLite store backing channel gateway state."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.path = (db_path or DEFAULT_STORE_PATH).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()

    def get_thread(self, channel: str, thread_id: str) -> ThreadRecord | None:
        """Fetch a thread record by ``(channel, thread_id)``, or ``None``."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT channel, thread_id, session_id, subject, last_message_id,
                       status, created_at, updated_at
                FROM threads
                WHERE channel = ? AND thread_id = ?
                """,
                (channel, thread_id),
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
        status: str = "idle",
    ) -> ThreadRecord:
        """Insert or update a channel thread mapping and return the stored record."""
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO threads (
                    channel, thread_id, session_id, subject, last_message_id,
                    status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel, thread_id) DO UPDATE SET
                    session_id = excluded.session_id,
                    subject = excluded.subject,
                    last_message_id = COALESCE(excluded.last_message_id, threads.last_message_id),
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (channel, thread_id, session_id, subject, last_message_id, status, now, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                """
                SELECT channel, thread_id, session_id, subject, last_message_id,
                       status, created_at, updated_at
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
    ) -> None:
        """Update a thread's status and optionally its latest message ID."""
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE threads
                SET status = ?,
                    last_message_id = COALESCE(?, last_message_id),
                    updated_at = ?
                WHERE channel = ? AND thread_id = ?
                """,
                (status, last_message_id, now, channel, thread_id),
            )
            self._conn.commit()

    def list_threads(self, channel: str | None = None, limit: int = 50) -> list[ThreadRecord]:
        """Return recently updated threads, optionally filtered by *channel*."""
        with self._lock:
            if channel is None:
                rows = self._conn.execute(
                    """
                    SELECT channel, thread_id, session_id, subject, last_message_id,
                           status, created_at, updated_at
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
                           status, created_at, updated_at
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
            self._conn.commit()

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
