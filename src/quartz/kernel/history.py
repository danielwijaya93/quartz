"""On-demand FTS5 history search and session transcript reader for the kernel."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from quartz.storage.db import QuartzDB, default_db_path

_MAX_SEARCH_LIMIT = 50
_MAX_READ_LIMIT = 100
_MAX_MSG_CHARS = 1200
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


def _format_message_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    parts: list[str] = []
    if isinstance(content, str):
        if content.strip():
            parts.append(content.strip())
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype in ("text", "input_text", "output_text"):
                txt = block.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
            elif btype == "tool_use":
                name = block.get("name") or "tool"
                parts.append(f"[tool_use: {name}]")
            elif btype == "tool_result":
                inner = block.get("content")
                if isinstance(inner, str) and inner.strip():
                    parts.append(f"[tool_result: {_truncate_text(inner, 300)}]")
    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if isinstance(tc, dict):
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
        rows = db.read_connection().execute(
            f"""
            SELECT session_id, cwd, origin, title, updated_at
            FROM sessions_index
            WHERE has_messages = 1 AND cwd != '' {cwd_clause}
            ORDER BY updated_at DESC
            LIMIT ? OFFSET ?
            """,
            params,
        ).fetchall()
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


def search_history(
    query: str,
    *,
    limit: int = 10,
    db_path: Path | None = None,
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
        rows = db.read_connection().execute(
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
        ).fetchall()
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
    for raw_line in jsonl_path.read_text(encoding="utf-8").splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            record = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        rtype = record.get("type")
        if rtype == "meta":
            title = str(record.get("name") or title)
            cwd = str(record.get("cwd") or cwd)
        elif rtype == "meta_patch" and isinstance(record.get("patch"), dict):
            patch = record["patch"]
            if patch.get("name"):
                title = str(patch["name"])
            if patch.get("cwd"):
                cwd = str(patch["cwd"])
        elif rtype == "message" and isinstance(record.get("message"), dict):
            messages.append(record["message"])
        elif rtype == "compaction" and isinstance(record.get("messages"), list):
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
