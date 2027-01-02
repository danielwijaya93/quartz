"""SQLite WAL session metadata index and FTS5 full-text search over JSONL logs."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from quartz._cache import TTLCache
from quartz.kernel.session_index_parser import (
    _MAX_FTS_CONTENT_CHARS,
    _CachedFileMeta,
    _normalize_meta,
    _parse_jsonl_for_index,
    _parse_jsonl_tail,
    _ParsedSession,
    _TailDelta,
    build_fts_query,
)
from quartz.storage import QuartzDB, default_db_path, get_shared_db

logger = logging.getLogger(__name__)

__all__ = [
    "SessionIndex",
    "build_fts_query",
    "get_session_index",
    "get_session_index_for_db",
]


_HOME_SESSIONS_DIR = (Path.home() / ".quartz" / "sessions").resolve()
_DIR_CACHE_TTL_S = 5.0
_DIR_CACHE_MAX = 512
_DIR_CACHE_LOCK = threading.Lock()
_DIR_CACHE: TTLCache[str, bool] = TTLCache(maxsize=_DIR_CACHE_MAX, ttl=_DIR_CACHE_TTL_S)
# Sentinel stored in ``sessions_index.content_chars`` when per-turn write-through
# updated metadata without rewriting ``sessions_fts``. Refreshed lazily on search
# or during ``sync_dir``.
_FTS_DIRTY = -1


def _is_dir(path: str) -> bool:
    with _DIR_CACHE_LOCK:
        cached = _DIR_CACHE.get(path)
    if cached is not None:
        return cached
    try:
        exists = Path(path).is_dir()
    except OSError:
        exists = False
    with _DIR_CACHE_LOCK:
        _DIR_CACHE[path] = exists
    return exists


class SessionIndex:
    """SQLite WAL index + FTS5 search engine synced incrementally with JSONL session files."""

    def __init__(self, db: QuartzDB) -> None:
        self._db = db
        self._sync_lock = threading.Lock()
        # Track the directory mtime_ns observed on the last sync_dir so new
        # sessions created by other terminals / channels become visible without
        # rescanning on every read when the directory is unchanged.
        self._initial_sync_done = False
        self._synced_dir_sig: dict[Path, tuple[int, int]] = {}

    def invalidate_cache(self) -> None:
        """No-op kept for API compatibility; metadata is always read fresh from SQLite."""

    def _upsert_full_locked(
        self,
        conn: sqlite3.Connection,
        item: _ParsedSession,
        *,
        update_fts: bool = True,
    ) -> int:
        has_msgs_flag = 1 if item.has_messages and item.cwd else 0
        content_chars = len(item.content) if update_fts else (_FTS_DIRTY if has_msgs_flag else 0)
        row = conn.execute(
            """
            INSERT INTO sessions_index
                (session_id, cwd, origin, name, title, has_messages, message_count,
                 last_user_preview, content_chars, mtime_ns, file_size, inode, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                cwd = excluded.cwd,
                origin = excluded.origin,
                name = excluded.name,
                title = excluded.title,
                has_messages = excluded.has_messages,
                message_count = excluded.message_count,
                last_user_preview = excluded.last_user_preview,
                content_chars = excluded.content_chars,
                mtime_ns = excluded.mtime_ns,
                file_size = excluded.file_size,
                inode = excluded.inode,
                updated_at = excluded.updated_at
            RETURNING rowid
            """,
            (
                item.session_id,
                item.cwd or "",
                item.origin,
                item.name,
                item.title,
                has_msgs_flag,
                item.message_count,
                item.last_user_preview,
                content_chars,
                item.mtime_ns,
                item.file_size,
                item.inode,
                item.updated_at,
            ),
        ).fetchone()
        idx_rowid = int(row[0])
        if update_fts:
            conn.execute("DELETE FROM sessions_fts WHERE rowid = ?", (idx_rowid,))
            if has_msgs_flag:
                fts_title = (
                    f"{item.name} {item.title}".strip() if item.name and item.name not in item.title else item.title
                )
                conn.execute(
                    "INSERT INTO sessions_fts (rowid, session_id, title, content) VALUES (?, ?, ?, ?)",
                    (idx_rowid, item.session_id, fts_title, item.content),
                )
        elif not has_msgs_flag:
            conn.execute("DELETE FROM sessions_fts WHERE rowid = ?", (idx_rowid,))
        return idx_rowid

    def _apply_tail_delta_locked(
        self,
        conn: sqlite3.Connection,
        delta: _TailDelta,
        *,
        update_fts: bool = True,
    ) -> int | None:
        row = conn.execute(
            """
            SELECT rowid, cwd, origin, name, title, has_messages, message_count,
                   last_user_preview, content_chars, file_size, inode
            FROM sessions_index
            WHERE session_id = ?
            """,
            (delta.session_id,),
        ).fetchone()
        if row is None:
            return None
        if int(row["file_size"]) != delta.prev_file_size or int(row["inode"]) != delta.inode:
            return None

        idx_rowid = int(row["rowid"])
        cwd: str | None = str(row["cwd"]) or None
        origin = str(row["origin"])
        prev_name = str(row["name"] or "")
        name = prev_name
        if delta.meta_patches:
            cwd, origin, name = _normalize_meta(delta.meta_patches, cwd=cwd, origin=origin, name=name)

        prev_title = str(row["title"] or "")
        new_title = prev_title or delta.first_title
        prev_has_msgs = int(row["has_messages"])
        new_msg_count = int(row["message_count"]) + delta.added_messages
        new_has_msgs = 1 if (new_msg_count > 0 and cwd) else 0
        new_last_preview = delta.last_user_preview or str(row["last_user_preview"] or "")
        prev_chars = int(row["content_chars"])

        added_text = "\n".join(delta.added_chunks)
        need_fts_update = (
            (new_has_msgs != prev_has_msgs)
            or (new_has_msgs == 1 and (new_title != prev_title or name != prev_name))
            or (new_has_msgs == 1 and bool(added_text) and prev_chars < _MAX_FTS_CONTENT_CHARS)
        )

        new_content_chars = prev_chars
        if not update_fts:
            if not new_has_msgs:
                new_content_chars = 0
                if prev_has_msgs:
                    conn.execute("DELETE FROM sessions_fts WHERE rowid = ?", (idx_rowid,))
            elif need_fts_update:
                new_content_chars = _FTS_DIRTY
        elif prev_chars == _FTS_DIRTY:
            # Previously deferred FTS update — let caller fall back to a full re-index.
            return None
        elif need_fts_update:
            if new_has_msgs:
                existing_fts = conn.execute("SELECT content FROM sessions_fts WHERE rowid = ?", (idx_rowid,)).fetchone()
                prev_content = str(existing_fts["content"]) if existing_fts is not None else ""
                if added_text and len(prev_content) < _MAX_FTS_CONTENT_CHARS:
                    sep = "\n" if prev_content else ""
                    budget = _MAX_FTS_CONTENT_CHARS - len(prev_content) - len(sep)
                    merged_content = f"{prev_content}{sep}{added_text[:budget]}" if budget > 0 else prev_content
                else:
                    merged_content = prev_content
                new_content_chars = len(merged_content)
                fts_title = f"{name} {new_title}".strip() if name and name not in new_title else new_title
                conn.execute("DELETE FROM sessions_fts WHERE rowid = ?", (idx_rowid,))
                conn.execute(
                    "INSERT INTO sessions_fts (rowid, session_id, title, content) VALUES (?, ?, ?, ?)",
                    (idx_rowid, delta.session_id, fts_title, merged_content),
                )
            else:
                new_content_chars = 0
                conn.execute("DELETE FROM sessions_fts WHERE rowid = ?", (idx_rowid,))

        conn.execute(
            """
            UPDATE sessions_index
            SET cwd = ?, origin = ?, name = ?, title = ?, has_messages = ?,
                message_count = ?, last_user_preview = ?, content_chars = ?,
                mtime_ns = ?, file_size = ?, inode = ?, updated_at = ?
            WHERE rowid = ?
            """,
            (
                cwd or "",
                origin,
                name,
                new_title,
                new_has_msgs,
                new_msg_count,
                new_last_preview,
                new_content_chars,
                delta.mtime_ns,
                delta.file_size,
                delta.inode,
                delta.updated_at,
                idx_rowid,
            ),
        )
        return idx_rowid

    def _scan_disk_files(self, root: Path) -> dict[str, tuple[Path, os.stat_result]] | None:
        disk_files: dict[str, tuple[Path, os.stat_result]] = {}
        if not root.is_dir():
            return disk_files
        try:
            with os.scandir(root) as it:
                for entry in it:
                    if not entry.name.endswith(".jsonl") or not entry.is_file():
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    disk_files[entry.name[:-6]] = (Path(entry.path), st)
        except OSError:
            logger.debug("Failed to scan sessions directory %s", root, exc_info=True)
            return None
        return disk_files

    def _load_existing_meta(self, _root: Path) -> tuple[dict[str, _CachedFileMeta], set[str]]:
        rows = (
            self._db.read_connection()
            .execute("SELECT rowid, session_id, mtime_ns, file_size, inode, content_chars FROM sessions_index")
            .fetchall()
        )
        meta: dict[str, _CachedFileMeta] = {}
        dirty_fts: set[str] = set()
        for r in rows:
            sid = str(r["session_id"])
            meta[sid] = _CachedFileMeta(
                mtime_ns=int(r["mtime_ns"]),
                file_size=int(r["file_size"]),
                inode=int(r["inode"]),
                rowid=int(r["rowid"]),
            )
            if int(r["content_chars"]) == _FTS_DIRTY:
                dirty_fts.add(sid)
        return meta, dirty_fts

    def _apply_sync_writes(
        self,
        existing: dict[str, _CachedFileMeta],
        deleted_ids: list[str],
        tail_updates: list[tuple[Path, os.stat_result, _TailDelta]],
        full_updates: list[_ParsedSession],
    ) -> None:
        with self._db.write_transaction() as conn:
            if deleted_ids:
                delete_rowids: list[tuple[int]] = []
                for sid in deleted_ids:
                    cached_meta = existing.get(sid)
                    if cached_meta is not None and cached_meta.rowid > 0:
                        delete_rowids.append((cached_meta.rowid,))
                    else:
                        r = conn.execute("SELECT rowid FROM sessions_index WHERE session_id = ?", (sid,)).fetchone()
                        if r is not None:
                            delete_rowids.append((int(r[0]),))
                if delete_rowids:
                    conn.executemany("DELETE FROM sessions_fts WHERE rowid = ?", delete_rowids)
                conn.executemany(
                    "DELETE FROM sessions_index WHERE session_id = ?",
                    [(sid,) for sid in deleted_ids],
                )
            for path, st, delta in tail_updates:
                idx_rowid = self._apply_tail_delta_locked(conn, delta)
                if idx_rowid is None:
                    idx_rowid = self._upsert_full_locked(conn, _parse_jsonl_for_index(path, st))
                existing[delta.session_id] = _CachedFileMeta(
                    mtime_ns=delta.mtime_ns, file_size=delta.file_size, inode=delta.inode, rowid=idx_rowid
                )
            for item in full_updates:
                idx_rowid = self._upsert_full_locked(conn, item)
                existing[item.session_id] = _CachedFileMeta(
                    mtime_ns=item.mtime_ns, file_size=item.file_size, inode=item.inode, rowid=idx_rowid
                )

    def _sync_once(self, root: Path) -> None:
        """Sync ``root`` on first read and whenever ``root``'s mtime or entry count changes."""
        try:
            sig = (root.stat().st_mtime_ns, len(os.listdir(root)))
        except OSError:
            sig = (-1, -1)
        with self._sync_lock:
            if self._initial_sync_done and self._synced_dir_sig.get(root) == sig:
                return
        self.sync_dir(root)
        with self._sync_lock:
            self._synced_dir_sig[root] = sig

    def _read_file_stat_row(self, session_id: str) -> sqlite3.Row | None:
        return (
            self._db.read_connection()
            .execute(
                "SELECT mtime_ns, file_size, inode FROM sessions_index WHERE session_id = ?",
                (session_id,),
            )
            .fetchone()
        )

    @staticmethod
    def _is_stat_fresh(row: sqlite3.Row | None, st: os.stat_result) -> bool:
        if row is None or int(row["inode"]) != st.st_ino:
            return False
        cur_mtime = int(row["mtime_ns"])
        cur_size = int(row["file_size"])
        return cur_mtime > st.st_mtime_ns or (cur_mtime == st.st_mtime_ns and cur_size >= st.st_size)

    def sync_file(self, jsonl_path: Path) -> None:
        """Fold one file's latest append into the metadata index (the write-through path).

        Costs one row lookup plus a tail parse of the appended bytes; falls back
        to a full parse when the file was rewritten or has no index row yet.
        FTS5 re-indexing is deferred (marked via ``_FTS_DIRTY``) so per-turn saves
        avoid O(N^2) delete+reinsert churn in ``sessions_fts``.
        """
        session_id = jsonl_path.stem
        try:
            st = jsonl_path.stat()
        except OSError:
            return
        row = self._read_file_stat_row(session_id)
        if row is not None and (
            int(row["mtime_ns"]) == st.st_mtime_ns
            and int(row["file_size"]) == st.st_size
            and int(row["inode"]) == st.st_ino
        ):
            return

        delta: _TailDelta | None = None
        full_item: _ParsedSession | None = None
        if row is not None and int(row["inode"]) == st.st_ino and st.st_size > int(row["file_size"]) > 0:
            delta = _parse_jsonl_tail(jsonl_path, int(row["file_size"]), st)
        if delta is None:
            full_item = _parse_jsonl_for_index(jsonl_path, st)

        with self._sync_lock:
            cur_row = self._read_file_stat_row(session_id)
            if self._is_stat_fresh(cur_row, st):
                return
            if (
                delta is not None
                and cur_row is not None
                and int(cur_row["file_size"]) == delta.prev_file_size
                and int(cur_row["inode"]) == delta.inode
            ):
                with self._db.write_transaction() as conn:
                    if self._apply_tail_delta_locked(conn, delta, update_fts=False) is not None:
                        return
            elif full_item is not None:
                with self._db.write_transaction() as conn:
                    self._upsert_full_locked(conn, full_item, update_fts=False)
                return

        # Rare race: tail delta was invalidated between parse and lock acquisition;
        # full-parse outside the lock before retrying the write.
        full_item = _parse_jsonl_for_index(jsonl_path, st)
        with self._sync_lock:
            cur_row = self._read_file_stat_row(session_id)
            if self._is_stat_fresh(cur_row, st):
                return
            with self._db.write_transaction() as conn:
                self._upsert_full_locked(conn, full_item, update_fts=False)

    def refresh_dirty_fts(self, sessions_dir: Path) -> None:
        """Materialize any sessions marked ``_FTS_DIRTY`` into ``sessions_fts``."""
        root = sessions_dir.resolve()
        if not root.is_dir():
            return
        with self._sync_lock:
            rows = (
                self._db.read_connection()
                .execute(
                    "SELECT rowid, session_id FROM sessions_index WHERE content_chars = ?",
                    (_FTS_DIRTY,),
                )
                .fetchall()
            )
            if not rows:
                return
            updates: list[_ParsedSession] = []
            missing: list[tuple[int, str]] = []
            for r in rows:
                rowid = int(r["rowid"])
                sid = str(r["session_id"])
                path = root / f"{sid}.jsonl"
                try:
                    st = path.stat()
                except OSError:
                    missing.append((rowid, sid))
                    continue
                updates.append(_parse_jsonl_for_index(path, st))
            if not updates and not missing:
                return
            with self._db.write_transaction() as conn:
                if missing:
                    conn.executemany("DELETE FROM sessions_fts WHERE rowid = ?", [(rowid,) for rowid, _ in missing])
                    conn.executemany("DELETE FROM sessions_index WHERE session_id = ?", [(sid,) for _, sid in missing])
                for item in updates:
                    self._upsert_full_locked(conn, item, update_fts=True)

    def sync_dir(self, sessions_dir: Path) -> None:
        """Incrementally sync ``sessions_index`` and ``sessions_fts`` with ``sessions_dir``."""
        root = sessions_dir.resolve()
        with self._sync_lock:
            disk_files = self._scan_disk_files(root)
            if disk_files is None:
                return
            existing, dirty_fts = self._load_existing_meta(root)
            deleted_ids = [sid for sid in existing if sid not in disk_files]
            tail_updates: list[tuple[Path, os.stat_result, _TailDelta]] = []
            full_updates: list[_ParsedSession] = []

            for sid, (path, st) in disk_files.items():
                prev = existing.get(sid)
                if sid in dirty_fts:
                    full_updates.append(_parse_jsonl_for_index(path, st))
                    continue
                if prev is not None and prev.mtime_ns == st.st_mtime_ns and prev.file_size == st.st_size:
                    continue
                if prev is not None and prev.inode != 0 and prev.inode == st.st_ino and st.st_size > prev.file_size > 0:
                    delta = _parse_jsonl_tail(path, prev.file_size, st)
                    if delta is not None:
                        tail_updates.append((path, st, delta))
                        continue
                full_updates.append(_parse_jsonl_for_index(path, st))

            if not deleted_ids and not tail_updates and not full_updates:
                self._initial_sync_done = True
                return

            self._apply_sync_writes(existing, deleted_ids, tail_updates, full_updates)
            self._initial_sync_done = True

    def list_all(
        self,
        sessions_dir: Path,
        *,
        cwd: Path | None = None,
        cursor: str | None = None,
        limit: int | None = 50,
        origins: tuple[str, ...] | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """List non-empty sessions newest-first using SQLite keyset pagination."""
        root = sessions_dir.resolve()
        if not root.is_dir():
            return [], None
        if origins is not None and len(origins) == 0:
            return [], None
        self._sync_once(root)

        conn = self._db.read_connection()
        target_cwd = str(cwd.resolve()) if cwd is not None else None
        base_where = "has_messages = 1 AND cwd = ?" if target_cwd is not None else "has_messages = 1 AND cwd != ''"
        params: list[object] = [target_cwd] if target_cwd is not None else []
        if origins:
            base_where += f" AND origin IN ({', '.join('?' for _ in origins)})"
            params.extend(origins)

        if cursor is not None:
            cursor_row = conn.execute(
                f"SELECT updated_at, session_id FROM sessions_index WHERE {base_where} AND session_id = ?",
                [*params, cursor],
            ).fetchone()
            if cursor_row is None:
                return [], None
            base_where += " AND (updated_at < ? OR (updated_at = ? AND session_id < ?))"
            cursor_ts = float(cursor_row["updated_at"])
            cursor_sid = str(cursor_row["session_id"])
            params.extend([cursor_ts, cursor_ts, cursor_sid])

        limit_clause = ""
        if limit is not None:
            limit_clause = " LIMIT ?"
            params.append(max(0, int(limit)) + 1)

        rows = conn.execute(
            f"""
            SELECT session_id, cwd, origin, name, title, updated_at
            FROM sessions_index
            WHERE {base_where}
            ORDER BY updated_at DESC, session_id DESC{limit_clause}
            """,
            params,
        ).fetchall()

        has_more = limit is not None and len(rows) > limit
        page_rows = rows[:limit] if limit is not None else rows

        results: list[dict[str, Any]] = []
        for row in page_rows:
            row_cwd = str(row["cwd"])
            entry: dict[str, Any] = {
                "sessionId": str(row["session_id"]),
                "cwd": row_cwd,
                "updatedAt": datetime.fromtimestamp(float(row["updated_at"]), tz=UTC).isoformat(),
                "origin": str(row["origin"]),
                "cwdExists": _is_dir(row_cwd),
            }
            name = str(row["name"] or "")
            if name:
                entry["name"] = name
            title = str(row["title"] or "")
            if title:
                entry["title"] = title
            results.append(entry)

        next_cursor = results[-1]["sessionId"] if (has_more and results) else None
        return results, next_cursor

    def list_for_cwd(
        self, sessions_dir: Path, cwd: Path, *, origins: tuple[str, ...] | None = None
    ) -> list[dict[str, Any]]:
        """List non-empty sessions for ``cwd`` newest-first using the SQLite index."""
        root = sessions_dir.resolve()
        if not root.is_dir():
            return []
        if origins is not None and len(origins) == 0:
            return []
        self._sync_once(root)
        target_cwd = str(cwd.resolve())
        origin_clause = ""
        origin_params: tuple[str, ...] = ()
        if origins:
            origin_clause = f" AND origin IN ({', '.join('?' for _ in origins)})"
            origin_params = tuple(origins)
        rows = (
            self._db.read_connection()
            .execute(
                f"""
            SELECT session_id, name, title, last_user_preview, message_count, updated_at
            FROM sessions_index
            WHERE has_messages = 1 AND cwd = ?{origin_clause}
            ORDER BY updated_at DESC, session_id DESC
            """,
                (target_cwd, *origin_params),
            )
            .fetchall()
        )
        results: list[dict[str, Any]] = []
        for row in rows:
            title = str(row["title"] or "")
            last_user_preview = str(row["last_user_preview"] or "")
            updated_ts = float(row["updated_at"])
            entry: dict[str, Any] = {
                "id": str(row["session_id"]),
                "updated_at": datetime.fromtimestamp(updated_ts).strftime("%Y-%m-%d %H:%M"),
                "updated_at_ts": updated_ts,
                "message_count": int(row["message_count"]),
                # ``preview`` is kept for compatibility: it is the last prompt.
                # Prefer ``title`` (first prompt) + ``last_user_preview`` when labelling.
                "preview": last_user_preview or title,
                "title": title,
                "last_user_preview": last_user_preview,
            }
            name = str(row["name"] or "")
            if name:
                entry["name"] = name
            results.append(entry)
        return results

    def resolve_by_name(
        self,
        sessions_dir: Path,
        name: str,
        cwd: Path,
    ) -> str | None:
        """Return the newest session ID matching *name* in *cwd*, or None."""
        cleaned = name.strip()
        if not cleaned:
            return None
        root = sessions_dir.resolve()
        if not root.is_dir():
            return None
        self._sync_once(root)
        target_cwd = str(cwd.resolve())
        row = (
            self._db.read_connection()
            .execute(
                """
            SELECT session_id
            FROM sessions_index
            WHERE has_messages = 1 AND cwd = ? AND name = ?
            ORDER BY updated_at DESC, session_id DESC
            LIMIT 1
            """,
                (target_cwd, cleaned),
            )
            .fetchone()
        )
        return str(row["session_id"]) if row is not None else None

    def search(
        self,
        sessions_dir: Path,
        query: str,
        *,
        cwd: Path | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Full-text search across session titles and transcripts via SQLite FTS5."""
        fts_expr = build_fts_query(query)
        if fts_expr is None:
            return []
        root = sessions_dir.resolve()
        if not root.is_dir():
            return []
        self._sync_once(root)
        self.refresh_dirty_fts(root)

        capped_limit = max(1, min(int(limit), 200))
        target_cwd = str(cwd.resolve()) if cwd is not None else None
        params: list[object] = [fts_expr]
        cwd_clause = ""
        if target_cwd is not None:
            cwd_clause = "AND i.cwd = ?"
            params.append(target_cwd)
        params.append(capped_limit)

        rows = (
            self._db.read_connection()
            .execute(
                f"""
            SELECT
                i.session_id,
                i.cwd,
                i.origin,
                i.title,
                i.updated_at,
                snippet(sessions_fts, 2, '', '', '...', 18) AS snippet_text
            FROM sessions_fts
            JOIN sessions_index i ON i.rowid = sessions_fts.rowid
            WHERE sessions_fts MATCH ? AND i.has_messages = 1 AND i.cwd != '' {cwd_clause}
            ORDER BY bm25(sessions_fts), i.updated_at DESC
            LIMIT ?
            """,
                params,
            )
            .fetchall()
        )

        out: list[dict[str, Any]] = []
        for row in rows:
            row_cwd = str(row["cwd"])
            title = str(row["title"] or "")
            raw_snippet = str(row["snippet_text"] or "").strip()
            snippet = " ".join(raw_snippet.split()) if raw_snippet else title
            entry: dict[str, Any] = {
                "sessionId": str(row["session_id"]),
                "cwd": row_cwd,
                "updatedAt": datetime.fromtimestamp(float(row["updated_at"]), tz=UTC).isoformat(),
                "origin": str(row["origin"]),
                "cwdExists": _is_dir(row_cwd),
                "snippet": snippet,
            }
            if title:
                entry["title"] = title
            out.append(entry)
        return out


_SESSION_INDEXES_LOCK = threading.Lock()
_SESSION_INDEXES: dict[Path, SessionIndex] = {}


def get_session_index_for_db(db_path: Path) -> SessionIndex:
    """Return the cached ``SessionIndex`` bound to ``db_path`` (sharing one lock per DB)."""
    resolved_db = db_path.expanduser().resolve()
    with _SESSION_INDEXES_LOCK:
        cached = _SESSION_INDEXES.get(resolved_db)
        if cached is not None and not cached._db.closed:
            return cached
        idx = SessionIndex(get_shared_db(resolved_db))
        _SESSION_INDEXES[resolved_db] = idx
        return idx


def get_session_index(sessions_dir: Path | None = None) -> SessionIndex:
    """Return a cached ``SessionIndex`` backed by the shared SQLite DB for ``sessions_dir``."""
    env_dir = os.environ.get("SESSION_DIR", "").strip()
    if sessions_dir is None and not env_dir:
        db_path = default_db_path()
    else:
        resolved = (
            sessions_dir.expanduser().resolve() if sessions_dir is not None else Path(env_dir).expanduser().resolve()
        )
        if resolved == _HOME_SESSIONS_DIR and not env_dir:
            # The default sessions dir shares the app DB, whichever spelling
            # (None or explicit) the caller used, so Session write-through and
            # Session.list_* reads always land on the same index.
            db_path = default_db_path()
        else:
            # Place the isolated index DB beside `sessions_dir` so tests inspecting
            # `sessions_dir.iterdir()` only ever see session `.jsonl` / `.snapshot` entries.
            db_path = (resolved.parent / f".{resolved.name}-index.db").resolve()

    return get_session_index_for_db(db_path)
