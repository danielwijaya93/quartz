"""SQLite WAL session metadata index and FTS5 full-text search over JSONL logs."""

from __future__ import annotations

import dataclasses
import logging
import os
import re
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cachetools import TTLCache

from quartz.core.images import content_to_text
from quartz.kernel.records import (
    COMPACTION,
    MESSAGE,
    META,
    META_PATCH,
    decode_lines,
    meta_fields,
    read_tail_bytes,
    type_of,
)
from quartz.storage import QuartzDB, default_db_path, get_shared_db

logger = logging.getLogger(__name__)

__all__ = [
    "SessionIndex",
    "build_fts_query",
    "get_session_index",
]

_MAX_FTS_CONTENT_CHARS = 256 * 1024
_ORIGIN_CLI = "cli"
_ORIGINS = frozenset({_ORIGIN_CLI})
_TOKEN_RE = re.compile(r"\w+", flags=re.UNICODE)


@dataclasses.dataclass(frozen=True)
class _ParsedSession:
    session_id: str
    cwd: str | None
    origin: str
    name: str
    title: str
    last_user_preview: str
    message_count: int
    has_messages: bool
    content: str
    mtime_ns: int
    file_size: int
    inode: int
    updated_at: float


@dataclasses.dataclass(frozen=True)
class _TailDelta:
    session_id: str
    meta_patches: dict[str, Any]
    added_messages: int
    first_title: str
    last_user_preview: str
    added_chunks: tuple[str, ...]
    mtime_ns: int
    file_size: int
    inode: int
    updated_at: float


@dataclasses.dataclass(frozen=True)
class _CachedFileMeta:
    mtime_ns: int
    file_size: int
    inode: int
    rowid: int


_DIR_CACHE_TTL_S = 5.0
_DIR_CACHE_MAX = 512
_DIR_CACHE_LOCK = threading.Lock()
_DIR_CACHE: TTLCache[str, bool] = TTLCache(maxsize=_DIR_CACHE_MAX, ttl=_DIR_CACHE_TTL_S)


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


def _extract_preview(msg: Any) -> str:
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return ""
    text = content_to_text(msg.get("content", "")).strip().replace("\n", " ")
    if text and not text.startswith("["):
        return (text[:70] + "...") if len(text) > 70 else text
    return ""


def _extract_searchable_text(msg: Any) -> str:
    if not isinstance(msg, dict):
        return ""
    role = msg.get("role")
    if role not in ("user", "assistant"):
        return ""
    text = content_to_text(msg.get("content", "")).strip()
    if not text:
        return ""
    if role == "user" and text.startswith("["):
        return ""
    return text


def _normalize_meta(
    fields: dict[str, Any], *, cwd: str | None, origin: str, name: str
) -> tuple[str | None, str, str]:
    """Session fields after applying a `meta`/`meta_patch` payload.

    Blank strings read as "no value": `cwd` falls back to `None`, `name` to `""`,
    and an unknown origin to the CLI origin.
    """
    if "cwd" in fields:
        raw_cwd = fields.get("cwd")
        cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else None
    if "origin" in fields:
        raw_origin = fields.get("origin")
        origin = raw_origin if raw_origin in _ORIGINS else _ORIGIN_CLI
    if "name" in fields:
        raw_name = fields.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else ""
    return cwd, origin, name


class _Scanner:
    """One-pass session record accumulator shared by the full and tail parses.

    Both paths walk the same records with the same field semantics. The tail
    parse additionally bails (returns `None`) on `meta`/`compaction`, i.e. when
    the prefix changed underneath it and only a full re-parse is correct.
    """

    def __init__(self, *, tail: bool) -> None:
        self.tail = tail
        self.cwd: str | None = None
        self.origin = _ORIGIN_CLI
        self.name = ""
        self.seen_meta = False
        self.message_count = 0
        self.title = ""
        self.last_user_preview = ""
        self.chunks: list[str] = []
        self.total_chars = 0
        self.meta_patches: dict[str, Any] = {}
        self.tail_viable = True

    def absorb_preview(self, msg: Any) -> None:
        preview = _extract_preview(msg)
        if not preview:
            return
        if not self.title:
            self.title = preview
        self.last_user_preview = preview

    def absorb_content(self, msg: Any) -> None:
        if self.total_chars >= _MAX_FTS_CONTENT_CHARS:
            return
        piece = _extract_searchable_text(msg)
        if not piece:
            return
        remaining = _MAX_FTS_CONTENT_CHARS - self.total_chars
        self.chunks.append(piece[:remaining])
        self.total_chars += min(len(piece), remaining)

    def absorb_meta(self, record: dict[str, Any]) -> None:
        if self.seen_meta:
            return
        self.seen_meta = True
        fields = meta_fields(record)
        if fields is not None:
            self.cwd, self.origin, self.name = _normalize_meta(
                fields, cwd=self.cwd, origin=self.origin, name=self.name
            )

    def absorb_patch(self, record: dict[str, Any]) -> None:
        if self.tail:
            self.meta_patches.update(record.get("patch") or ())
            return
        fields = meta_fields(record)
        if fields is not None:
            self.cwd, self.origin, self.name = _normalize_meta(
                fields, cwd=self.cwd, origin=self.origin, name=self.name
            )

    def absorb_message(self, record: dict[str, Any]) -> None:
        self.message_count += 1
        msg = record.get("message")
        self.absorb_preview(msg)
        self.absorb_content(msg)

    def absorb_compaction(self, record: dict[str, Any]) -> None:
        # `messages` is typed as a list in the codec; a non-list rides along as a
        # single message, which happens to match the generic `or ()` fallback the
        # old inline parse used when the field was absent.
        raw = record.get("messages")
        compacted = raw if isinstance(raw, list) else (raw if raw is not None else ())
        self.message_count = len(compacted)
        self.last_user_preview = ""
        for msg in compacted:
            self.absorb_preview(msg)
        for msg in compacted:
            self.absorb_content(msg)

    def absorb(self, record: dict[str, Any]) -> None:
        """Fold one record into the scan. Sets `tail_viable=False` to force a re-parse."""
        fields = meta_fields(record)
        if fields is not None and self.tail and type_of(record) == META:
            self.tail_viable = False
            return
        if type_of(record) == META:
            self.absorb_meta(record)
        elif type_of(record) == META_PATCH:
            self.absorb_patch(record)
        elif type_of(record) == MESSAGE:
            self.absorb_message(record)
        elif type_of(record) == COMPACTION:
            if self.tail:
                self.tail_viable = False
                return
            self.absorb_compaction(record)

    def scan(self, records: Any) -> _Scanner:
        for record in records:
            self.absorb(record)
            if not self.tail_viable:
                break
        return self


def _empty_parsed(session_id: str, st: os.stat_result) -> _ParsedSession:
    return _ParsedSession(
        session_id=session_id,
        cwd=None,
        origin=_ORIGIN_CLI,
        name="",
        title="",
        last_user_preview="",
        message_count=0,
        has_messages=False,
        content="",
        mtime_ns=st.st_mtime_ns,
        file_size=st.st_size,
        inode=st.st_ino,
        updated_at=st.st_mtime,
    )


def _parsed_from(scanner: _Scanner, session_id: str, st: os.stat_result) -> _ParsedSession:
    return _ParsedSession(
        session_id=session_id,
        cwd=scanner.cwd,
        origin=scanner.origin,
        name=scanner.name,
        title=scanner.title,
        last_user_preview=scanner.last_user_preview,
        message_count=scanner.message_count,
        has_messages=scanner.message_count > 0,
        content="\n".join(scanner.chunks),
        mtime_ns=st.st_mtime_ns,
        file_size=st.st_size,
        inode=st.st_ino,
        updated_at=st.st_mtime,
    )


def _parse_jsonl_for_index(jsonl_path: Path, st: os.stat_result) -> _ParsedSession:
    """Full scan of one session log into index fields. Empty (not raised) on read failure."""
    try:
        with jsonl_path.open("r", encoding="utf-8") as handle:
            scanner = _Scanner(tail=False).scan(decode_lines(handle))
    except OSError:
        return _empty_parsed(jsonl_path.stem, st)
    return _parsed_from(scanner, jsonl_path.stem, st)


def _parse_jsonl_tail(jsonl_path: Path, prev_size: int, st: os.stat_result) -> _TailDelta | None:
    """Parse only appended JSONL bytes past ``prev_size``; return None if full re-parse is needed."""
    raw_tail = read_tail_bytes(jsonl_path, prev_size)
    if raw_tail is None:
        return None
    try:
        text = raw_tail.decode("utf-8")
    except UnicodeDecodeError:
        return None

    scanner = _Scanner(tail=True).scan(decode_lines(text.splitlines()))
    if not scanner.tail_viable:
        return None
    return _TailDelta(
        session_id=jsonl_path.stem,
        meta_patches=scanner.meta_patches,
        added_messages=scanner.message_count,
        first_title=scanner.title,
        last_user_preview=scanner.last_user_preview,
        added_chunks=tuple(scanner.chunks),
        mtime_ns=st.st_mtime_ns,
        file_size=st.st_size,
        inode=st.st_ino,
        updated_at=st.st_mtime,
    )


def build_fts_query(raw_query: str) -> str | None:
    """Convert arbitrary user text into a safe FTS5 MATCH expression, or ``None`` if empty."""
    tokens = _TOKEN_RE.findall(raw_query.strip())
    if not tokens:
        return None
    # Cap token count so pathological inputs cannot produce massive FTS5 plans.
    limited = tokens[:16]
    return " AND ".join(f'"{tok}"*' for tok in limited)


class SessionIndex:
    """SQLite WAL index + FTS5 search engine synced incrementally with JSONL session files."""

    def __init__(self, db: QuartzDB) -> None:
        self._db = db
        self._cache_lock = threading.Lock()
        self._existing_cache_dir: Path | None = None
        self._existing_cache: dict[str, _CachedFileMeta] | None = None

    def invalidate_cache(self) -> None:
        """Drop the in-memory stat cache so the next sync_dir reloads from SQLite."""
        with self._cache_lock:
            self._existing_cache_dir = None
            self._existing_cache = None

    def _upsert_full_locked(self, conn: sqlite3.Connection, item: _ParsedSession) -> int:
        has_msgs_flag = 1 if item.has_messages and item.cwd else 0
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
                len(item.content),
                item.mtime_ns,
                item.file_size,
                item.inode,
                item.updated_at,
            ),
        ).fetchone()
        idx_rowid = int(row[0])
        conn.execute("DELETE FROM sessions_fts WHERE rowid = ?", (idx_rowid,))
        if has_msgs_flag:
            conn.execute(
                "INSERT INTO sessions_fts (rowid, session_id, title, content) VALUES (?, ?, ?, ?)",
                (idx_rowid, item.session_id, item.title, item.content),
            )
        return idx_rowid

    def _apply_tail_delta_locked(self, conn: sqlite3.Connection, delta: _TailDelta) -> int | None:
        row = conn.execute(
            """
            SELECT rowid, cwd, origin, name, title, has_messages, message_count,
                   last_user_preview, content_chars
            FROM sessions_index
            WHERE session_id = ?
            """,
            (delta.session_id,),
        ).fetchone()
        if row is None:
            return None

        idx_rowid = int(row["rowid"])
        cwd: str | None = str(row["cwd"]) or None
        origin = str(row["origin"])
        name = str(row["name"] or "")
        if delta.meta_patches:
            cwd, origin, name = _normalize_meta(
                delta.meta_patches, cwd=cwd, origin=origin, name=name
            )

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
            or (new_has_msgs == 1 and new_title != prev_title)
            or (new_has_msgs == 1 and bool(added_text) and prev_chars < _MAX_FTS_CONTENT_CHARS)
        )

        new_content_chars = prev_chars
        if need_fts_update:
            if new_has_msgs:
                existing_fts = conn.execute(
                    "SELECT content FROM sessions_fts WHERE rowid = ?", (idx_rowid,)
                ).fetchone()
                prev_content = str(existing_fts["content"]) if existing_fts is not None else ""
                if added_text and len(prev_content) < _MAX_FTS_CONTENT_CHARS:
                    sep = "\n" if prev_content else ""
                    budget = _MAX_FTS_CONTENT_CHARS - len(prev_content) - len(sep)
                    merged_content = (
                        f"{prev_content}{sep}{added_text[:budget]}" if budget > 0 else prev_content
                    )
                else:
                    merged_content = prev_content
                new_content_chars = len(merged_content)
                conn.execute("DELETE FROM sessions_fts WHERE rowid = ?", (idx_rowid,))
                conn.execute(
                    "INSERT INTO sessions_fts (rowid, session_id, title, content) VALUES (?, ?, ?, ?)",
                    (idx_rowid, delta.session_id, new_title, merged_content),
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

    def sync_dir(self, sessions_dir: Path) -> None:
        """Incrementally sync ``sessions_index`` and ``sessions_fts`` with ``sessions_dir``."""
        root = sessions_dir.resolve()
        disk_files: dict[str, tuple[Path, os.stat_result]] = {}
        if root.is_dir():
            try:
                with os.scandir(root) as it:
                    for entry in it:
                        if not entry.name.endswith(".jsonl") or not entry.is_file():
                            continue
                        try:
                            st = entry.stat()
                        except OSError:
                            continue
                        sid = entry.name[:-6]
                        disk_files[sid] = (Path(entry.path), st)
            except OSError:
                logger.debug("Failed to scan sessions directory %s", root, exc_info=True)
                return

        with self._cache_lock:
            if self._existing_cache is not None and self._existing_cache_dir == root:
                existing = dict(self._existing_cache)
            else:
                existing = None

        if existing is None:
            existing_rows = self._db.read_connection().execute(
                "SELECT rowid, session_id, mtime_ns, file_size, inode FROM sessions_index"
            ).fetchall()
            existing = {
                str(r["session_id"]): _CachedFileMeta(
                    mtime_ns=int(r["mtime_ns"]),
                    file_size=int(r["file_size"]),
                    inode=int(r["inode"]),
                    rowid=int(r["rowid"]),
                )
                for r in existing_rows
            }
            with self._cache_lock:
                self._existing_cache_dir = root
                self._existing_cache = dict(existing)

        deleted_ids = [sid for sid in existing if sid not in disk_files]
        tail_updates: list[tuple[Path, os.stat_result, _TailDelta]] = []
        full_updates: list[_ParsedSession] = []

        for sid, (path, st) in disk_files.items():
            prev = existing.get(sid)
            if prev is not None and prev.mtime_ns == st.st_mtime_ns and prev.file_size == st.st_size:
                continue
            if (
                prev is not None
                and prev.inode != 0
                and prev.inode == st.st_ino
                and st.st_size > prev.file_size > 0
            ):
                delta = _parse_jsonl_tail(path, prev.file_size, st)
                if delta is not None:
                    tail_updates.append((path, st, delta))
                    continue
            full_updates.append(_parse_jsonl_for_index(path, st))

        if not deleted_ids and not tail_updates and not full_updates:
            return

        with self._db.write_transaction() as conn:
            if deleted_ids:
                delete_rowids: list[tuple[int]] = []
                for sid in deleted_ids:
                    cached_meta = existing.get(sid)
                    if cached_meta is not None and cached_meta.rowid > 0:
                        delete_rowids.append((cached_meta.rowid,))
                    else:
                        r = conn.execute(
                            "SELECT rowid FROM sessions_index WHERE session_id = ?", (sid,)
                        ).fetchone()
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
                    full_item = _parse_jsonl_for_index(path, st)
                    idx_rowid = self._upsert_full_locked(conn, full_item)
                existing[delta.session_id] = _CachedFileMeta(
                    mtime_ns=delta.mtime_ns,
                    file_size=delta.file_size,
                    inode=delta.inode,
                    rowid=idx_rowid,
                )

            for item in full_updates:
                idx_rowid = self._upsert_full_locked(conn, item)
                existing[item.session_id] = _CachedFileMeta(
                    mtime_ns=item.mtime_ns,
                    file_size=item.file_size,
                    inode=item.inode,
                    rowid=idx_rowid,
                )

        for sid in deleted_ids:
            existing.pop(sid, None)
        with self._cache_lock:
            self._existing_cache_dir = root
            self._existing_cache = existing

    def list_all(
        self,
        sessions_dir: Path,
        *,
        cwd: Path | None = None,
        cursor: str | None = None,
        limit: int | None = 50,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """List non-empty sessions newest-first using SQLite keyset pagination."""
        root = sessions_dir.resolve()
        if not root.is_dir():
            return [], None
        self.sync_dir(root)

        conn = self._db.read_connection()
        target_cwd = str(cwd.resolve()) if cwd is not None else None
        base_where = "has_messages = 1 AND cwd = ?" if target_cwd is not None else "has_messages = 1 AND cwd != ''"
        params: list[object] = [target_cwd] if target_cwd is not None else []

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

    def list_for_cwd(self, sessions_dir: Path, cwd: Path) -> list[dict[str, Any]]:
        """List non-empty sessions for ``cwd`` newest-first using the SQLite index."""
        root = sessions_dir.resolve()
        if not root.is_dir():
            return []
        self.sync_dir(root)
        target_cwd = str(cwd.resolve())
        rows = self._db.read_connection().execute(
            """
            SELECT session_id, name, title, last_user_preview, message_count, updated_at
            FROM sessions_index
            WHERE has_messages = 1 AND cwd = ?
            ORDER BY mtime_ns DESC, session_id DESC
            """,
            (target_cwd,),
        ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            preview = str(row["last_user_preview"] or row["title"] or "")
            entry: dict[str, Any] = {
                "id": str(row["session_id"]),
                "updated_at": datetime.fromtimestamp(float(row["updated_at"])).strftime("%Y-%m-%d %H:%M"),
                "message_count": int(row["message_count"]),
                "preview": preview,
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
        self.sync_dir(root)
        target_cwd = str(cwd.resolve())
        row = self._db.read_connection().execute(
            """
            SELECT session_id
            FROM sessions_index
            WHERE has_messages = 1 AND cwd = ? AND name = ?
            ORDER BY updated_at DESC, session_id DESC
            LIMIT 1
            """,
            (target_cwd, cleaned),
        ).fetchone()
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
        self.sync_dir(root)

        capped_limit = max(1, min(int(limit), 200))
        target_cwd = str(cwd.resolve()) if cwd is not None else None
        params: list[object] = [fts_expr]
        cwd_clause = ""
        if target_cwd is not None:
            cwd_clause = "AND i.cwd = ?"
            params.append(target_cwd)
        params.append(capped_limit)

        rows = self._db.read_connection().execute(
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
        ).fetchall()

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


def get_session_index(sessions_dir: Path | None = None) -> SessionIndex:
    """Return a cached ``SessionIndex`` backed by the shared SQLite DB for ``sessions_dir``."""
    env_dir = os.environ.get("SESSION_DIR", "").strip()
    if sessions_dir is None and not env_dir:
        db_path = default_db_path()
    else:
        resolved = (
            sessions_dir.expanduser().resolve()
            if sessions_dir is not None
            else Path(env_dir).expanduser().resolve()
        )
        # Place the isolated index DB beside `sessions_dir` so tests inspecting
        # `sessions_dir.iterdir()` only ever see session `.jsonl` / `.snapshot` entries.
        db_path = (resolved.parent / f".{resolved.name}-index.db").resolve()

    with _SESSION_INDEXES_LOCK:
        cached = _SESSION_INDEXES.get(db_path)
        if cached is not None and not cached._db.closed:
            return cached
        idx = SessionIndex(get_shared_db(db_path))
        _SESSION_INDEXES[db_path] = idx
        return idx
