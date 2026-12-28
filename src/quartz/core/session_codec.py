"""Record absorption, fingerprinting, and repair helpers for JSONL sessions."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from quartz.kernel.records import (
    COMPACTION,
    MESSAGE,
    META,
    META_PATCH,
    USAGE,
    meta_fields,
    type_of,
)

if TYPE_CHECKING:
    from quartz.core.session import Session

#: Which front end created a session. `"cli"` for terminal sessions, `"channel"`
#: for sessions driven over a channel (e.g. email). Sessions from older versions
#: may carry `"web"`, which now reads as `ORIGIN_CLI`.
ORIGIN_CLI = "cli"
ORIGIN_CHANNEL = "channel"
_ORIGINS = frozenset({ORIGIN_CLI, ORIGIN_CHANNEL})


def _apply_session_meta_dict(session: Session, rec: dict[str, Any]) -> None:
    if "origin" in rec:
        raw_origin = rec.get("origin")
        session.origin = raw_origin if raw_origin in _ORIGINS else ORIGIN_CLI
    if "name" in rec:
        raw_name = rec.get("name")
        session.name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
    if "todos" in rec:
        from quartz.core.todo import normalize_todos

        session._seen_todo_meta = True
        try:
            session.todos = normalize_todos(rec.get("todos"))
        except ValueError:
            session.todos = []
    for _field in (
        "provider",
        "model",
        "effort",
        "acp_session_id",
        "acp_cwd",
        "acp_model",
        "acp_thought_level",
        "acp_mode",
    ):
        if _field in rec:
            _raw = rec.get(_field)
            setattr(
                session,
                _field,
                _raw.strip() if isinstance(_raw, str) and _raw.strip() else None,
            )
    if "progress_every" in rec:
        raw_progress = rec.get("progress_every")
        if isinstance(raw_progress, int) and not isinstance(raw_progress, bool):
            from quartz.settings import validate_progress_every

            session.progress_every = raw_progress if validate_progress_every(raw_progress) else None
        else:
            session.progress_every = None


def _safe_int_dict(mapping: dict[Any, Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for k, v in mapping.items():
        try:
            out[str(k)] = int(v)
        except TypeError, ValueError:
            continue
    return out


def _resolve_session_jsonl(session_id: str, sessions_dir: Path) -> Path:
    """Validate `session_id` and return its JSONL path strictly inside `sessions_dir`."""
    if not isinstance(session_id, str) or not session_id or not session_id.strip():
        raise ValueError(f"Invalid session ID: {session_id!r}")
    if (
        session_id in (".", "..")
        or "/" in session_id
        or "\\" in session_id
        or "\x00" in session_id
        or Path(session_id).name != session_id
    ):
        raise ValueError(f"Invalid session ID: {session_id!r}")

    root = sessions_dir.resolve()
    jsonl_path = (root / f"{session_id}.jsonl").resolve()
    if not jsonl_path.is_relative_to(root) or jsonl_path.parent != root:
        raise ValueError(f"Invalid session ID {session_id!r}: path escapes sessions directory")
    return jsonl_path


def repair_dangling_tool_calls(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip or drop assistant tool_calls that lack matching tool responses."""
    repaired: list[dict[str, Any]] = []
    i = 0
    n = len(messages)
    while i < n:
        msg = messages[i]
        tool_calls = msg.get("tool_calls") if isinstance(msg, dict) and msg.get("role") == "assistant" else None
        if not tool_calls:
            repaired.append(msg)
            i += 1
            continue

        expected_ids = [str(tc.get("id", "")) for tc in tool_calls if isinstance(tc, dict)]
        j = i + 1
        found_ids: set[str] = set()
        tool_msgs: list[dict[str, Any]] = []
        while j < n and isinstance(messages[j], dict) and messages[j].get("role") == "tool":
            tool_msgs.append(messages[j])
            tc_id = str(messages[j].get("tool_call_id", ""))
            if tc_id:
                found_ids.add(tc_id)
            j += 1

        if expected_ids and all(eid in found_ids for eid in expected_ids):
            repaired.append(msg)
            repaired.extend(tool_msgs)
        else:
            content = msg.get("content")
            has_text = isinstance(content, str) and bool(content.strip())
            if has_text:
                cleaned = {k: v for k, v in msg.items() if k != "tool_calls"}
                repaired.append(cleaned)
        i = j
    return repaired


def _absorb_load_record(session: Session, messages: list[dict[str, Any]], record: dict[str, Any]) -> None:
    """Fold one record into a session being loaded, in log order."""
    rec_type = type_of(record)
    if rec_type == META:
        _apply_session_meta_dict(session, record)
        return
    if rec_type == META_PATCH:
        fields = meta_fields(record)
        if fields is not None:
            _apply_session_meta_dict(session, fields)
        return
    if rec_type == MESSAGE:
        if isinstance(record.get("message"), dict):
            messages.append(record["message"])
        return
    if rec_type == COMPACTION:
        if isinstance(record.get("messages"), list):
            messages[:] = record["messages"]
        return
    if rec_type == USAGE and isinstance(record.get("usage"), dict):
        session.last_usage = _safe_int_dict(record["usage"])
