"""Write-side row merges for `SessionIndex`: full upserts and tail-delta applies.

Split from `session_index.py` (the read/coordination half) so each module
stays within its line budget; both functions run inside the caller's
transaction and sync lock.
"""

from __future__ import annotations

import sqlite3

from quartz.core.session_index_parser import (
    _MAX_FTS_CONTENT_CHARS,
    _normalize_meta,
    _ParsedSession,
    _TailDelta,
)


def upsert_full(conn: sqlite3.Connection, item: _ParsedSession) -> int:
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

def apply_tail_delta(conn: sqlite3.Connection, delta: _TailDelta) -> int | None:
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
