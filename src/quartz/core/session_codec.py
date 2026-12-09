"""Record absorption, fingerprinting, and repair helpers for JSONL sessions."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import operator
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from quartz.core.images import content_to_text
from quartz.kernel.records import (
    COMPACTION,
    MESSAGE,
    META,
    META_PATCH,
    UI_META,
    USAGE,
    meta_fields,
    type_of,
)

if TYPE_CHECKING:
    from quartz.core.session import Session

#: Which front end created a session. Only `"cli"` is written today; sessions from
#: older versions may carry `"web"`, which now reads as `ORIGIN_CLI`.
ORIGIN_CLI = "cli"
_ORIGINS = frozenset({ORIGIN_CLI})


def _is_dir(path: str) -> bool:
    """Whether a recorded cwd still exists. A vanished worktree is not an error."""
    try:
        return Path(path).is_dir()
    except OSError:
        return False


@dataclasses.dataclass(frozen=True)
class _SessionFacts:
    """What a session list needs, without loading the full transcript."""

    has_messages: bool
    cwd: str | None
    origin: str
    preview: str = ""


_SESSION_FACTS_LOCK = threading.Lock()
_SESSION_FACTS_CACHE: dict[str, tuple[int, int, _SessionFacts]] = {}
_SESSION_FACTS_MAX = 4096


def _safe_mtime(path: Path) -> float | None:
    """Return mtime for `path`, or None if the file vanished or is unreadable."""
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _sorted_jsonl_files(root: Path) -> list[tuple[Path, float]]:
    """Return `(path, mtime)` pairs sorted newest-first, skipping vanished files."""
    items: list[tuple[Path, float]] = []
    for path in root.glob("*.jsonl"):
        mtime = _safe_mtime(path)
        if mtime is not None:
            items.append((path, mtime))
    items.sort(key=operator.itemgetter(1), reverse=True)
    return items


def _message_fingerprint(msg: dict[str, Any]) -> bytes:
    """Compact 16-byte content hash for detecting in-place prefix mutations without deep copies."""
    encoded = json.dumps(msg, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.blake2b(encoded, digest_size=16).digest()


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
    if "progress_every" in rec:
        raw_progress = rec.get("progress_every")
        if isinstance(raw_progress, int) and not isinstance(raw_progress, bool):
            from quartz.settings import validate_progress_every

            session.progress_every = raw_progress if validate_progress_every(raw_progress) else None
        else:
            session.progress_every = None


def _safe_int_set(items: list[Any]) -> set[int]:
    out: set[int] = set()
    for item in items:
        try:
            out.add(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _safe_int_dict(mapping: dict[Any, Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for k, v in mapping.items():
        try:
            out[str(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return out


def _absorb_ui_meta(
    session: Session,
    ui_meta: Any,
    *,
    replace_steering: bool,
    clear_first: bool,
) -> None:
    """Fold a record's `ui_meta` into the loaded session's cell/steering state."""
    if not isinstance(ui_meta, dict):
        return
    if clear_first:
        session.steering_indices.clear()
    cell_meta = ui_meta.get("cell_meta")
    if isinstance(cell_meta, dict):
        session.cell_meta.update(cell_meta)
    steering = ui_meta.get("steering_indices")
    if isinstance(steering, list):
        parsed = _safe_int_set(steering)
        if replace_steering:
            session.steering_indices = parsed
        else:
            session.steering_indices.update(parsed)


@dataclasses.dataclass
class _Facts:
    """Mutable accumulator for the single-pass listing scan."""

    has_messages: bool = False
    cwd: str | None = None
    origin: str = ORIGIN_CLI
    seen_meta: bool = False
    preview: str = ""

    def to_facts(self) -> _SessionFacts:
        return _SessionFacts(self.has_messages, self.cwd, self.origin, self.preview)


def _preview_from_message(msg: Any) -> str:
    """Extract a one-line preview from a user message dict, or `""`."""
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return ""
    text = content_to_text(msg.get("content", "")).strip().replace("\n", " ")
    if text and not text.startswith("["):
        return (text[:70] + "...") if len(text) > 70 else text
    return ""


def _absorb_meta_fields(facts: _Facts, fields: dict[str, Any]) -> None:
    """Apply a `meta`/`meta_patch` payload to the facts being gathered."""
    if "cwd" in fields:
        facts.cwd = fields.get("cwd")
    if "origin" in fields:
        raw_origin = fields.get("origin")
        facts.origin = raw_origin if raw_origin in _ORIGINS else ORIGIN_CLI


def _absorb_record(facts: _Facts, rec: dict[str, Any]) -> None:
    rec_type = type_of(rec)
    if rec_type == META:
        if not facts.seen_meta:
            facts.seen_meta = True
            fields = meta_fields(rec)
            if fields is not None:
                _absorb_meta_fields(facts, fields)
        return
    if rec_type == META_PATCH:
        fields = meta_fields(rec)
        if fields is not None:
            _absorb_meta_fields(facts, fields)
        return
    if rec_type == MESSAGE:
        facts.has_messages = True
        if not facts.preview:
            facts.preview = _preview_from_message(rec.get("message"))
        return
    if rec_type == COMPACTION:
        facts.has_messages = True
        if not facts.preview:
            for msg in rec.get("messages") or ():
                facts.preview = _preview_from_message(msg)
                if facts.preview:
                    break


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


def _absorb_load_record(
    session: Session, messages: list[dict[str, Any]], record: dict[str, Any]
) -> None:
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
            ui_meta = record.get("ui_meta")
            if isinstance(ui_meta, dict) and ui_meta.get("is_steering"):
                session.steering_indices.add(len(messages) - 1)
        return
    if rec_type == COMPACTION:
        if isinstance(record.get("messages"), list):
            messages[:] = record["messages"]
            ui_meta = record.get("ui_meta")
            if isinstance(ui_meta, dict):
                if isinstance(ui_meta.get("cell_meta"), dict):
                    session.cell_meta.update(ui_meta["cell_meta"])
                if isinstance(ui_meta.get("steering_indices"), list):
                    session.steering_indices = _safe_int_set(ui_meta["steering_indices"])
                else:
                    session.steering_indices.clear()
            else:
                session.steering_indices.clear()
        return
    if rec_type == UI_META:
        _absorb_ui_meta(session, record, replace_steering=False, clear_first=False)
        return
    if rec_type == USAGE and isinstance(record.get("usage"), dict):
        session.last_usage = _safe_int_dict(record["usage"])
