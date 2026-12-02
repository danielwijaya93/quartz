"""SQLite-backed store for Quartz Bots v2 specs, snapshots, memory, threads, and secrets."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from quartz.bots.models import (
    MAX_MEMORY_CHARS,
    BotSnapshot,
    BotSpec,
    BotValidationError,
    BotWakeupRun,
    validate_bot_id,
)
from quartz.storage.db import QuartzDB, get_shared_db, resolve_store_db_path

_TG_TOKEN_URL_RE = re.compile(r"/bot[0-9]+:[A-Za-z0-9_-]+/")


def scrub_telegram_tokens(text: str) -> str:
    """Scrub Telegram bot tokens from URLs in logs or error messages."""
    return _TG_TOKEN_URL_RE.sub("/bot<REDACTED>/", text)


class BotStore:
    """Persistent store for BotSpec, versioned snapshots, capped memory, and thread mappings."""

    def __init__(self, db_or_dir: QuartzDB | Path | str | None = None) -> None:
        if isinstance(db_or_dir, QuartzDB):
            self._db = db_or_dir
        else:
            db_path = (
                resolve_store_db_path(
                    Path(db_or_dir),
                    env_var="QUARTZ_BOTS_DIR",
                    explicit=True,
                )
                if db_or_dir is not None
                else None
            )
            self._db = get_shared_db(db_path)

    @property
    def db(self) -> QuartzDB:
        return self._db

    def list_bots(self) -> list[BotSpec]:
        with self._db.read_connection() as conn:
            rows = conn.execute(
                "SELECT spec_json FROM bot_specs ORDER BY created_at ASC, bot_id ASC"
            ).fetchall()
        return [BotSpec.from_dict(json.loads(str(row[0]))) for row in rows]

    def get_bot(self, bot_id: str) -> BotSpec | None:
        cleaned = validate_bot_id(bot_id)
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT spec_json FROM bot_specs WHERE bot_id = ?", (cleaned,)
            ).fetchone()
        if row is None:
            return None
        return BotSpec.from_dict(json.loads(str(row[0])))

    def create_bot(
        self,
        spec: BotSpec,
        *,
        memory_md: str = "",
        actor: str = "bot_creator",
        reason: str = "initial creation",
    ) -> BotSpec:
        spec.validate()
        if len(memory_md) > MAX_MEMORY_CHARS:
            raise BotValidationError(
                f"Initial memory exceeds {MAX_MEMORY_CHARS} chars ({len(memory_md)})"
            )
        now = time.time()
        spec.created_at = now
        spec.updated_at = now
        spec_json = json.dumps(spec.to_dict(), sort_keys=True)
        with self._db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT 1 FROM bot_specs WHERE bot_id = ?", (spec.id,)
            ).fetchone()
            if existing is not None:
                raise ValueError(f"Bot {spec.id!r} already exists")
            conn.execute(
                """
                INSERT INTO bot_specs (bot_id, name, enabled, spec_json, memory_md, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (spec.id, spec.name, int(spec.enabled), spec_json, memory_md, now, now),
            )
            conn.execute(
                """
                INSERT INTO bot_snapshots (bot_id, spec_json, memory_md, reason, actor, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (spec.id, spec_json, memory_md, reason, actor, now),
            )
        return spec

    def update_bot(
        self,
        spec: BotSpec,
        *,
        actor: str = "user",
        reason: str = "update",
    ) -> BotSpec:
        spec.validate()
        now = time.time()
        with self._db.write_transaction() as conn:
            row = conn.execute(
                "SELECT created_at, memory_md FROM bot_specs WHERE bot_id = ?", (spec.id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Bot {spec.id!r} not found")
            spec.created_at = float(row[0])
            spec.updated_at = now
            memory_md = str(row[1])
            spec_json = json.dumps(spec.to_dict(), sort_keys=True)
            conn.execute(
                """
                UPDATE bot_specs
                SET name = ?, enabled = ?, spec_json = ?, updated_at = ?
                WHERE bot_id = ?
                """,
                (spec.name, int(spec.enabled), spec_json, now, spec.id),
            )
            conn.execute(
                """
                INSERT INTO bot_snapshots (bot_id, spec_json, memory_md, reason, actor, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (spec.id, spec_json, memory_md, reason, actor, now),
            )
        return spec

    def set_enabled(self, bot_id: str, enabled: bool, *, actor: str = "user") -> BotSpec:
        bot = self.get_bot(bot_id)
        if bot is None:
            raise KeyError(f"Bot {bot_id!r} not found")
        bot.enabled = bool(enabled)
        return self.update_bot(bot, actor=actor, reason="enable" if enabled else "pause")

    def delete_bot(self, bot_id: str) -> bool:
        cleaned = validate_bot_id(bot_id)
        with self._db.write_transaction() as conn:
            cur = conn.execute("DELETE FROM bot_specs WHERE bot_id = ?", (cleaned,))
            conn.execute("DELETE FROM bot_snapshots WHERE bot_id = ?", (cleaned,))
            conn.execute("DELETE FROM bot_secrets WHERE bot_id = ?", (cleaned,))
            conn.execute("DELETE FROM bot_threads WHERE bot_id = ?", (cleaned,))
            conn.execute("DELETE FROM bot_approvals WHERE bot_id = ?", (cleaned,))
            return cur.rowcount > 0

    def get_memory(self, bot_id: str) -> str:
        cleaned = validate_bot_id(bot_id)
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT memory_md FROM bot_specs WHERE bot_id = ?", (cleaned,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Bot {bot_id!r} not found")
        return str(row[0])

    def update_memory(
        self,
        bot_id: str,
        memory_md: str,
        *,
        actor: str = "bot",
        reason: str = "memory update",
    ) -> str:
        cleaned = validate_bot_id(bot_id)
        if len(memory_md) > MAX_MEMORY_CHARS:
            raise BotValidationError(
                f"MEMORY.md exceeds {MAX_MEMORY_CHARS} chars ({len(memory_md)}); prune stale entries first"
            )
        now = time.time()
        with self._db.write_transaction() as conn:
            row = conn.execute(
                "SELECT spec_json FROM bot_specs WHERE bot_id = ?", (cleaned,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Bot {bot_id!r} not found")
            spec_json = str(row[0])
            conn.execute(
                "UPDATE bot_specs SET memory_md = ?, updated_at = ? WHERE bot_id = ?",
                (memory_md, now, cleaned),
            )
            conn.execute(
                """
                INSERT INTO bot_snapshots (bot_id, spec_json, memory_md, reason, actor, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (cleaned, spec_json, memory_md, reason, actor, now),
            )
        return memory_md

    def list_snapshots(self, bot_id: str, *, limit: int = 20) -> list[BotSnapshot]:
        cleaned = validate_bot_id(bot_id)
        with self._db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT id, bot_id, spec_json, memory_md, reason, actor, created_at
                FROM bot_snapshots
                WHERE bot_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (cleaned, max(1, limit)),
            ).fetchall()
        return [
            BotSnapshot(
                id=int(r[0]),
                bot_id=str(r[1]),
                spec_json=str(r[2]),
                memory_md=str(r[3]),
                reason=str(r[4]),
                actor=str(r[5]),
                created_at=float(r[6]),
            )
            for r in rows
        ]

    def rollback_snapshot(self, bot_id: str, snapshot_id: int, *, actor: str = "user") -> BotSpec:
        cleaned = validate_bot_id(bot_id)
        now = time.time()
        with self._db.write_transaction() as conn:
            snap = conn.execute(
                "SELECT spec_json, memory_md FROM bot_snapshots WHERE id = ? AND bot_id = ?",
                (snapshot_id, cleaned),
            ).fetchone()
            if snap is None:
                raise KeyError(f"Snapshot {snapshot_id} for bot {bot_id!r} not found")
            spec = BotSpec.from_dict(json.loads(str(snap[0])))
            spec.updated_at = now
            spec_json = json.dumps(spec.to_dict(), sort_keys=True)
            memory_md = str(snap[1])
            conn.execute(
                """
                UPDATE bot_specs
                SET name = ?, enabled = ?, spec_json = ?, memory_md = ?, updated_at = ?
                WHERE bot_id = ?
                """,
                (spec.name, int(spec.enabled), spec_json, memory_md, now, cleaned),
            )
            conn.execute(
                """
                INSERT INTO bot_snapshots (bot_id, spec_json, memory_md, reason, actor, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (cleaned, spec_json, memory_md, f"rollback to #{snapshot_id}", actor, now),
            )
        return spec

    def get_thread_session(self, bot_id: str, channel: str, thread_key: str) -> str | None:
        cleaned = validate_bot_id(bot_id)
        with self._db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT session_id FROM bot_threads
                WHERE bot_id = ? AND channel = ? AND thread_key = ?
                """,
                (cleaned, channel, thread_key),
            ).fetchone()
        return str(row[0]) if row is not None else None

    def set_thread_session(
        self, bot_id: str, channel: str, thread_key: str, session_id: str
    ) -> None:
        cleaned = validate_bot_id(bot_id)
        now = time.time()
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO bot_threads (bot_id, channel, thread_key, session_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(bot_id, channel, thread_key)
                DO UPDATE SET session_id = excluded.session_id, updated_at = excluded.updated_at
                """,
                (cleaned, channel, thread_key, session_id, now),
            )

    def record_wakeup_run(self, run: BotWakeupRun) -> None:
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO bot_wakeup_runs
                    (run_id, bot_id, source, sender, trust_level, status, summary, created_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    status = excluded.status,
                    summary = excluded.summary,
                    finished_at = excluded.finished_at
                """,
                (
                    run.run_id,
                    run.bot_id,
                    run.source,
                    run.sender,
                    run.trust_level,
                    run.status,
                    run.summary,
                    run.created_at,
                    run.finished_at,
                ),
            )

    def list_wakeup_runs(self, bot_id: str, *, limit: int = 50) -> list[BotWakeupRun]:
        cleaned = validate_bot_id(bot_id)
        with self._db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT run_id, bot_id, source, sender, trust_level, status, summary, created_at, finished_at
                FROM bot_wakeup_runs
                WHERE bot_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (cleaned, max(1, limit)),
            ).fetchall()
        return [
            BotWakeupRun(
                run_id=str(r[0]),
                bot_id=str(r[1]),
                source=r[2],
                sender=str(r[3]),
                trust_level=r[4],
                status=str(r[5]),
                summary=str(r[6]),
                created_at=float(r[7]),
                finished_at=float(r[8]) if r[8] is not None else None,
            )
            for r in rows
        ]


class BotSecretStore:
    """Write-only / masked secret store for per-bot tokens (never stored in BotSpec or snapshots)."""

    def __init__(self, db_or_dir: QuartzDB | Path | str | None = None) -> None:
        if isinstance(db_or_dir, QuartzDB):
            self._db = db_or_dir
        else:
            db_path = (
                resolve_store_db_path(
                    Path(db_or_dir),
                    env_var="QUARTZ_BOTS_DIR",
                    explicit=True,
                )
                if db_or_dir is not None
                else None
            )
            self._db = get_shared_db(db_path)

    def set_secret(self, bot_id: str, name: str, value: str) -> None:
        cleaned_id = validate_bot_id(bot_id)
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("Secret name must not be empty")
        if not value:
            raise ValueError("Secret value must not be empty")
        now = time.time()
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO bot_secrets (bot_id, name, value, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(bot_id, name)
                DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (cleaned_id, cleaned_name, value, now),
            )

    def get_secret(self, bot_id: str, name: str) -> str | None:
        cleaned_id = validate_bot_id(bot_id)
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT value FROM bot_secrets WHERE bot_id = ? AND name = ?",
                (cleaned_id, name.strip()),
            ).fetchone()
        return str(row[0]) if row is not None else None

    def has_secret(self, bot_id: str, name: str) -> bool:
        return self.get_secret(bot_id, name) is not None

    def list_secret_names(self, bot_id: str) -> list[str]:
        cleaned_id = validate_bot_id(bot_id)
        with self._db.read_connection() as conn:
            rows = conn.execute(
                "SELECT name FROM bot_secrets WHERE bot_id = ? ORDER BY name ASC",
                (cleaned_id,),
            ).fetchall()
        return [str(r[0]) for r in rows]

    def delete_secrets(self, bot_id: str) -> int:
        cleaned_id = validate_bot_id(bot_id)
        with self._db.write_transaction() as conn:
            cur = conn.execute("DELETE FROM bot_secrets WHERE bot_id = ?", (cleaned_id,))
            return cur.rowcount

    @staticmethod
    def mask_value(value: str | None) -> str:
        if not value:
            return ""
        if len(value) <= 8:
            return "****"
        return f"{value[:4]}...{value[-4:]}"
