"""On-demand FTS5 history search and session transcript reader for the kernel."""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from quartz.kernel.records import COMPACTION, MESSAGE, iter_file_records, meta_fields, type_of
from quartz.storage.db import QuartzDB, default_db_path

_MAX_SEARCH_LIMIT = 50
_MAX_READ_LIMIT = 100
_MAX_MSG_CHARS = 1200
_MAX_FTS_CONTENT_CHARS = 256 * 1024
_FTS_DIRTY = -1
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_VALID_SID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _default_sessions_dir() -> Path:
    override = os.environ.get("SESSION_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".quartz" / "sessions").resolve()


def _build_fts_query(raw_query: str) -> str | None:
    tokens = _TOKEN_RE.findall(raw_query.strip())
    if not tokens:
        return None
    limited = tokens[:16]
    return " AND ".join(f'"{tok}"*' for tok in limited)


def _truncate_text(text: str, limit: int = _MAX_MSG_CHARS) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[:limit].rstrip()}... [truncated {len(cleaned) - limit} chars]"


def _format_content_block(block: Any) -> str | None:
    if not isinstance(block, dict):
        return None
    btype = block.get("type")
    if btype in ("text", "input_text", "output_text"):
        txt = block.get("text")
        return txt.strip() if isinstance(txt, str) and txt.strip() else None
    if btype == "tool_use":
        return f"[tool_use: {block.get('name') or 'tool'}]"
    if btype == "tool_result":
        inner = block.get("content")
        if isinstance(inner, str) and inner.strip():
            return f"[tool_result: {_truncate_text(inner, 300)}]"
    return None


def _format_message_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    parts: list[str] = []
    if isinstance(content, str):
        if content.strip():
            parts.append(content.strip())
    elif isinstance(content, list):
        for block in content:
            rendered = _format_content_block(block)
            if rendered:
                parts.append(rendered)
    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function")
            name = fn.get("name") if isinstance(fn, dict) else tc.get("name")
            if name:
                parts.append(f"[tool_call: {name}]")
    return _truncate_text("\n".join(parts))


def list_sessions(
    *,
    limit: int = 20,
    offset: int = 0,
    cwd: str | None = None,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """List recent non-empty Quartz sessions from SQLite sessions_index."""
    target_db = (db_path or default_db_path()).resolve()
    if not target_db.is_file():
        return []
    capped_limit = max(1, min(int(limit), _MAX_READ_LIMIT))
    safe_offset = max(0, int(offset))
    params: list[Any] = []
    cwd_clause = ""
    if cwd is not None and str(cwd).strip():
        cwd_clause = "AND cwd = ?"
        params.append(str(Path(str(cwd)).expanduser().resolve()))
    params.extend([capped_limit, safe_offset])

    db = QuartzDB(target_db)
    try:
        rows = (
            db.read_connection()
            .execute(
                f"""
            SELECT session_id, cwd, origin, title, updated_at
            FROM sessions_index
            WHERE has_messages = 1 AND cwd != '' {cwd_clause}
            ORDER BY updated_at DESC
            LIMIT ? OFFSET ?
            """,
                params,
            )
            .fetchall()
        )
    finally:
        db.close()

    out: list[dict[str, Any]] = []
    for row in rows:
        entry: dict[str, Any] = {
            "sessionId": str(row["session_id"]),
            "updatedAt": datetime.fromtimestamp(float(row["updated_at"]), tz=UTC).isoformat(),
            "cwd": str(row["cwd"]),
            "origin": str(row["origin"]),
        }
        title = str(row["title"] or "")
        if title:
            entry["title"] = title
        out.append(entry)
    return out


def _extract_searchable_text(msg: Any) -> str:
    if not isinstance(msg, dict):
        return ""
    role = msg.get("role")
    if role not in ("user", "assistant"):
        return ""
    raw = msg.get("content", "")
    if isinstance(raw, str):
        text = raw.strip()
    elif isinstance(raw, list):
        parts = [
            str(b.get("text", "")).strip()
            for b in raw
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
        ]
        text = "\n".join(parts).strip()
    else:
        return ""
    if not text or (role == "user" and text.startswith("[")):
        return ""
    return text


def _collect_fts_content(jsonl_path: Path) -> str:
    chunks: list[str] = []
    total = 0
    for record in iter_file_records(jsonl_path):
        rec_type = type_of(record)
        if rec_type == COMPACTION and isinstance(record.get("messages"), list):
            chunks.clear()
            total = 0
            for msg in record["messages"]:
                if total >= _MAX_FTS_CONTENT_CHARS:
                    break
                piece = _extract_searchable_text(msg)
                if piece:
                    rem = _MAX_FTS_CONTENT_CHARS - total
                    chunks.append(piece[:rem])
                    total += min(len(piece), rem)
        elif rec_type == MESSAGE and total < _MAX_FTS_CONTENT_CHARS:
            piece = _extract_searchable_text(record.get("message"))
            if piece:
                rem = _MAX_FTS_CONTENT_CHARS - total
                chunks.append(piece[:rem])
                total += min(len(piece), rem)
    return "\n".join(chunks)


def _refresh_dirty_fts(db: QuartzDB, sessions_dir: Path) -> None:
    """Materialize any ``sessions_index`` rows marked ``_FTS_DIRTY`` into ``sessions_fts``."""
    rows = (
        db.read_connection()
        .execute(
            "SELECT rowid, session_id, title FROM sessions_index WHERE content_chars = ? AND has_messages = 1",
            (_FTS_DIRTY,),
        )
        .fetchall()
    )
    if not rows:
        return
    updates: list[tuple[int, str, str, str]] = []
    for row in rows:
        sid = str(row["session_id"])
        path = sessions_dir / f"{sid}.jsonl"
        if not path.is_file():
            continue
        content = _collect_fts_content(path)
        updates.append((int(row["rowid"]), sid, str(row["title"] or ""), content))
    if not updates:
        return
    with db.write_transaction() as conn:
        for rowid, sid, title, content in updates:
            conn.execute("DELETE FROM sessions_fts WHERE rowid = ?", (rowid,))
            conn.execute(
                "INSERT INTO sessions_fts (rowid, session_id, title, content) VALUES (?, ?, ?, ?)",
                (rowid, sid, title, content),
            )
            conn.execute(
                "UPDATE sessions_index SET content_chars = ? WHERE rowid = ?",
                (len(content), rowid),
            )


def search_history(
    query: str,
    *,
    limit: int = 10,
    db_path: Path | None = None,
    sessions_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Search across all Quartz session transcripts via SQLite FTS5."""
    fts_expr = _build_fts_query(query)
    if fts_expr is None:
        return []
    target_db = (db_path or default_db_path()).resolve()
    if not target_db.is_file():
        return []
    capped = max(1, min(int(limit), _MAX_SEARCH_LIMIT))
    db = QuartzDB(target_db)
    try:
        refresh_dir = sessions_dir or (_default_sessions_dir() if db_path is None else None)
        if refresh_dir is not None and refresh_dir.is_dir():
            _refresh_dirty_fts(db, refresh_dir)
        rows = (
            db.read_connection()
            .execute(
                """
            SELECT
                i.session_id,
                i.cwd,
                i.origin,
                i.title,
                i.updated_at,
                snippet(sessions_fts, 2, '', '', '...', 18) AS snippet_text
            FROM sessions_fts
            JOIN sessions_index i ON i.rowid = sessions_fts.rowid
            WHERE sessions_fts MATCH ? AND i.has_messages = 1 AND i.cwd != ''
            ORDER BY bm25(sessions_fts), i.updated_at DESC
            LIMIT ?
            """,
                (fts_expr, capped),
            )
            .fetchall()
        )
    finally:
        db.close()

    out: list[dict[str, Any]] = []
    for row in rows:
        title = str(row["title"] or "")
        raw_snippet = str(row["snippet_text"] or "").strip()
        snippet = " ".join(raw_snippet.split()) if raw_snippet else title
        entry: dict[str, Any] = {
            "sessionId": str(row["session_id"]),
            "updatedAt": datetime.fromtimestamp(float(row["updated_at"]), tz=UTC).isoformat(),
            "cwd": str(row["cwd"]),
            "origin": str(row["origin"]),
            "snippet": snippet,
        }
        if title:
            entry["title"] = title
        out.append(entry)
    return out


def read_session(
    session_id: str,
    *,
    limit: int = 40,
    offset: int = 0,
    sessions_dir: Path | None = None,
) -> dict[str, Any]:
    """Load readable transcript turns from a session JSONL file by ID."""
    cleaned_id = session_id.strip()
    if not cleaned_id or not _VALID_SID_RE.match(cleaned_id):
        raise ValueError(f"Invalid session_id: {session_id!r}")
    root = (sessions_dir or _default_sessions_dir()).resolve()
    jsonl_path = (root / f"{cleaned_id}.jsonl").resolve()
    if jsonl_path.parent != root or not jsonl_path.is_file():
        raise FileNotFoundError(f"Session not found: {cleaned_id}")

    title = ""
    cwd = ""
    messages: list[dict[str, Any]] = []
    for record in iter_file_records(jsonl_path):
        fields = meta_fields(record)
        if fields is not None:
            title = str(fields.get("name") or title)
            cwd = str(fields.get("cwd") or cwd)
        elif type_of(record) == MESSAGE and isinstance(record.get("message"), dict):
            messages.append(record["message"])
        elif type_of(record) == COMPACTION and isinstance(record.get("messages"), list):
            messages = list(record["messages"])

    formatted: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "unknown")
        text = _format_message_text(msg)
        if not text:
            continue
        formatted.append({"index": idx, "role": role, "text": text})

    total = len(formatted)
    capped = max(1, min(int(limit), _MAX_READ_LIMIT))
    start = max(0, total + int(offset)) if int(offset) < 0 else min(int(offset), total)
    sliced = formatted[start : start + capped]
    return {
        "sessionId": cleaned_id,
        "title": title,
        "cwd": cwd,
        "totalMessages": total,
        "offset": start,
        "messages": sliced,
    }
