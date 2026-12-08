"""JSONL session persistence for Quartz conversations."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import operator
import os
import threading
import uuid
import warnings
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from quartz.core.images import content_to_text
from quartz.kernel.records import (
    COMPACTION,
    MESSAGE,
    META,
    META_PATCH,
    UI_META,
    USAGE,
    decode_line,
    meta_fields,
    type_of,
)


def default_sessions_dir() -> Path:
    env_dir = os.getenv("SESSION_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".quartz" / "sessions").resolve()


def _new_session_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


#: Which front end created a session. Only `"cli"` is written today; sessions from
#: older versions may carry `"web"`, which now reads as `ORIGIN_CLI`. A missing
#: value reads as `ORIGIN_CLI` everywhere, so no old file has to be rewritten.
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
    """What a session list needs, without loading the full transcript.

    `origin` is `"cli"` when the record has none, which is what every session
    written before the field existed is: a terminal session.
    """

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
    if "progress_every" in rec:
        raw_progress = rec.get("progress_every")
        if isinstance(raw_progress, int) and not isinstance(raw_progress, bool):
            from quartz.settings import validate_progress_every

            session.progress_every = raw_progress if validate_progress_every(raw_progress) else None
        else:
            session.progress_every = None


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
        if replace_steering:
            session.steering_indices = {int(i) for i in steering}
        else:
            session.steering_indices.update(int(i) for i in steering)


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
    """Strip or drop assistant tool_calls that lack matching tool responses.

    Providers reject requests where an assistant message with `tool_calls` is not
    immediately followed by `tool` messages covering every `tool_call_id`. If a
    broken history is loaded (or passed to the loop), drop any unanswered
    `tool_calls` (and any partial `tool` replies for them) so the conversation
    can continue.
    """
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
                    session.steering_indices = {int(i) for i in ui_meta["steering_indices"]}
                else:
                    session.steering_indices.clear()
            else:
                session.steering_indices.clear()
        return
    if rec_type == UI_META:
        _absorb_ui_meta(session, record, replace_steering=False, clear_first=False)
        return
    if rec_type == USAGE and isinstance(record.get("usage"), dict):
        session.last_usage = {k: int(v) for k, v in record["usage"].items()}

class Session:
    """Append-only JSONL conversation log for a Quartz session."""

    def __init__(self, session_id: str, sessions_dir: Path | None = None) -> None:
        self.sessions_dir = (sessions_dir or default_sessions_dir()).resolve()
        jsonl_path = _resolve_session_jsonl(session_id, self.sessions_dir)
        self.id = session_id
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.jsonl_path = jsonl_path
        # Which front end created this log; see `ORIGIN_CLI`. Set from the meta
        # record by `create`/`load`.
        self.origin = ORIGIN_CLI
        self.name: str | None = None
        self.progress_every: int | None = None
        self._persisted_count = 0
        self._persisted_hashes: list[bytes] = []
        self._pending_meta: dict[str, Any] | None = None
        self._io_lock = threading.RLock()
        self.last_usage: dict[str, int] | None = None
        self.cell_meta: dict[str, dict[str, Any]] = {}
        self.steering_indices: set[int] = set()
        self._persisted_ui_meta: tuple[dict[str, dict[str, Any]], tuple[int, ...]] = ({}, ())

    @classmethod
    def create(
        cls, cwd: Path, sessions_dir: Path | None = None, *, origin: str = ORIGIN_CLI
    ) -> Session:
        """Start a session log, stamping which front end created it.

        ``origin`` is recorded in the `meta` record because it is a property of the
        session. An unknown origin reads as a terminal session, so old logs still
        parse.
        """
        session = cls(_new_session_id(), sessions_dir=sessions_dir)
        session.origin = origin if origin in _ORIGINS else ORIGIN_CLI
        session._pending_meta = {
            "type": "meta",
            "id": session.id,
            "cwd": str(cwd.resolve()),
            "created_at": datetime.now(UTC).isoformat(),
            "origin": session.origin,
        }
        return session

    def _update_meta_field(self, key: str, value: Any) -> None:
        """Update a field in pending meta or append an O(1) `meta_patch` record to JSONL."""
        with self._io_lock:
            if self._pending_meta is not None:
                if value is None:
                    self._pending_meta.pop(key, None)
                else:
                    self._pending_meta[key] = value
            if not self.jsonl_path.is_file():
                return
            self._append_record({"type": "meta_patch", "patch": {key: value}})
            with _SESSION_FACTS_LOCK:
                _SESSION_FACTS_CACHE.pop(str(self.jsonl_path), None)

    def set_progress_every(self, value: int | None) -> None:
        """Persist or clear this session's progress_every override in meta and JSONL."""
        if value is not None:
            from quartz.settings import validate_progress_every

            if isinstance(value, bool) or not isinstance(value, int) or not validate_progress_every(value):
                raise ValueError("progress_every must be an integer between 0 and 1,000.")
        self.progress_every = value
        self._update_meta_field("progress_every", value)

    def set_name(self, name: str) -> str | None:
        """Set or clear this session's human-readable name in meta and JSONL."""
        cleaned = " ".join(name.split())
        normalized: str | None = cleaned if cleaned else None
        self.name = normalized
        self._update_meta_field("name", normalized)
        return normalized

    @classmethod
    def _read_session_facts(cls, jsonl_path: Path) -> _SessionFacts:
        """Parse session metadata and preview from *jsonl_path* in a single pass."""
        facts = _Facts()
        try:
            with jsonl_path.open("r", encoding="utf-8") as handle:
                for raw_line in handle:
                    # Skip JSON parsing on large message/tool lines once base facts are found,
                    # while still catching appended meta_patch lines at the tail of the log.
                    if facts.seen_meta and facts.has_messages and '"meta_patch"' not in raw_line:
                        continue
                    line = raw_line.strip()
                    if not line:
                        continue
                    rec = json.loads(line)
                    if not isinstance(rec, dict):
                        raise json.JSONDecodeError("session line is not a JSON object", line, 0)
                    _absorb_record(facts, rec)
        except (OSError, json.JSONDecodeError):
            return _SessionFacts(False, None, ORIGIN_CLI, "")
        return facts.to_facts()

    @classmethod
    def _inspect_session(cls, jsonl_path: Path) -> _SessionFacts:
        """Read what a listing needs, reusing cached facts when (mtime_ns, size) is unchanged."""
        key = str(jsonl_path)
        try:
            st = jsonl_path.stat()
        except OSError:
            return _SessionFacts(False, None, ORIGIN_CLI, "")
        sig = (st.st_mtime_ns, st.st_size)
        with _SESSION_FACTS_LOCK:
            cached = _SESSION_FACTS_CACHE.get(key)
            if cached is not None and cached[0] == sig[0] and cached[1] == sig[1]:
                return cached[2]
        facts = cls._read_session_facts(jsonl_path)
        with _SESSION_FACTS_LOCK:
            if len(_SESSION_FACTS_CACHE) >= _SESSION_FACTS_MAX:
                _SESSION_FACTS_CACHE.clear()
            _SESSION_FACTS_CACHE[key] = (sig[0], sig[1], facts)
        return facts

    @classmethod
    def recorded_cwd(cls, session_id: str, sessions_dir: Path | None = None) -> str | None:
        """The ``cwd`` a session's own `meta` record names, or ``None``.

        Read from the first line rather than by loading the transcript, because the
        caller only needs to know where to *build*: a resume that paid for the whole
        history first would start its kernel in the wrong folder and then find out.

        ``None`` means "no such log, or no `cwd` in it", and every caller reads that
        as "use your own directory". A folder that was deleted after the session was
        written is a fallback, not an error -- worktrees get removed.
        """
        root = (sessions_dir or default_sessions_dir()).resolve()
        path = _resolve_session_jsonl(session_id, root)
        if not path.is_file():
            return None
        return cls._inspect_session(path).cwd

    @classmethod
    def resolve_resume_target(
        cls,
        target: str,
        cwd: Path,
        sessions_dir: Path | None = None,
    ) -> str | None:
        """Resolve a resume target (exact session ID anywhere, or session name in *cwd*)."""
        cleaned = target.strip()
        if not cleaned:
            return None
        root = (sessions_dir or default_sessions_dir()).resolve()
        if not root.is_dir():
            return None
        try:
            jsonl_path = _resolve_session_jsonl(cleaned, root)
            if jsonl_path.is_file():
                return cleaned
        except ValueError:
            pass
        from quartz.core.session_index import get_session_index

        return get_session_index(sessions_dir).resolve_by_name(root, cleaned, cwd)

    @classmethod
    def latest_id(
        cls, cwd: Path | None = None, sessions_dir: Path | None = None
    ) -> str | None:
        root = (sessions_dir or default_sessions_dir()).resolve()
        if not root.is_dir():
            return None
        target_cwd = str(cwd.resolve()) if cwd is not None else None
        for f, _mtime in _sorted_jsonl_files(root):
            facts = cls._inspect_session(f)
            if not facts.has_messages:
                continue
            if target_cwd is not None and facts.cwd != target_cwd:
                continue
            return f.stem
        return None

    @classmethod
    def list_for_cwd(
        cls, cwd: Path, sessions_dir: Path | None = None
    ) -> list[dict[str, Any]]:
        """List non-empty sessions for `cwd`, sorted newest-first via SQLite SessionIndex."""
        root = (sessions_dir or default_sessions_dir()).resolve()
        if not root.is_dir():
            return []
        from quartz.core.session_index import get_session_index

        return get_session_index(sessions_dir).list_for_cwd(root, cwd)

    @classmethod
    def list_all(
        cls,
        cwd: Path | None = None,
        *,
        cursor: str | None = None,
        limit: int | None = 50,
        sessions_dir: Path | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """List non-empty sessions, newest-first, as ``SessionInfo`` dicts.

        ``cwd`` filters to a single working directory (absolute path); when
        ``None`` all sessions are returned. ``cursor`` is the opaque token
        returned by a previous call (the ``sessionId`` of the last entry of the
        previous page); the next page resumes strictly after it. ``limit=None``
        returns everything in one page. Returns ``(sessions, next_cursor)`` where
        ``next_cursor`` is ``None`` when no further page exists.

        Each entry carries ``origin`` and ``cwdExists`` besides the core session fields.
        ``cwdExists`` is computed here against this machine's filesystem: callers
        dim a folder whose directory has been deleted (worktrees get removed).
        """
        from quartz.core.session_index import get_session_index

        root = (sessions_dir or default_sessions_dir()).resolve()
        if not root.is_dir():
            return [], None
        index = get_session_index(sessions_dir)
        return index.list_all(root, cwd=cwd, cursor=cursor, limit=limit)

    @classmethod
    def search(
        cls,
        query: str,
        *,
        cwd: Path | None = None,
        limit: int = 50,
        sessions_dir: Path | None = None,
    ) -> list[dict[str, Any]]:
        """Full-text search across session titles and transcripts via SQLite FTS5."""
        from quartz.core.session_index import get_session_index

        root = (sessions_dir or default_sessions_dir()).resolve()
        if not root.is_dir():
            return []
        index = get_session_index(sessions_dir)
        return index.search(root, query, cwd=cwd, limit=limit)

    @classmethod
    def load(cls, session_id: str, sessions_dir: Path | None = None) -> tuple[Session, list[dict[str, Any]]]:
        session = cls(session_id, sessions_dir=sessions_dir)
        if not session.jsonl_path.is_file():
            raise FileNotFoundError(f"Session not found: {session.jsonl_path}")

        messages: list[dict[str, Any]] = []
        for raw_line in session.jsonl_path.read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            record = decode_line(raw_line)
            if record is None:
                warnings.warn(
                    f"Skipping corrupt JSONL line in {session.jsonl_path}: {raw_line.strip()!r}",
                    stacklevel=2,
                )
                continue
            _absorb_load_record(session, messages, record)

        session._persisted_count = len(messages)
        session._persisted_hashes = [_message_fingerprint(m) for m in messages]
        session._persisted_ui_meta = (
            copy.deepcopy(session.cell_meta),
            tuple(sorted(session.steering_indices)),
        )
        messages = repair_dangling_tool_calls(messages)
        return session, messages

    @classmethod
    def fork(
        cls, source_id: str, cwd: Path, sessions_dir: Path | None = None
    ) -> tuple[Session, list[dict[str, Any]]]:
        src, messages = cls.load(source_id, sessions_dir=sessions_dir)
        forked = cls.create(cwd, sessions_dir=src.sessions_dir, origin=src.origin)
        if src.progress_every is not None:
            forked.set_progress_every(src.progress_every)
        if messages:
            forked._ensure_meta_written()
            rec: dict[str, Any] = {"type": "compaction", "messages": messages}
            if src.cell_meta or src.steering_indices:
                forked.cell_meta = copy.deepcopy(src.cell_meta)
                forked.steering_indices = set(src.steering_indices)
                rec["ui_meta"] = {
                    "cell_meta": forked.cell_meta,
                    "steering_indices": sorted(forked.steering_indices),
                }
                forked._persisted_ui_meta = (
                    copy.deepcopy(forked.cell_meta),
                    tuple(sorted(forked.steering_indices)),
                )
            forked._append_record(rec)
            forked._persisted_count = len(messages)
            forked._persisted_hashes = [_message_fingerprint(m) for m in messages]
        if src.last_usage:
            forked.save_usage(src.last_usage)
        return forked, messages

    def _ensure_meta_written(self) -> None:
        with self._io_lock:
            if self._pending_meta is not None:
                self._append_record(self._pending_meta)
                self._pending_meta = None

    def _append_record(self, record: dict[str, Any]) -> None:
        with self._io_lock, self.jsonl_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def save_messages(self, messages: list[dict[str, Any]], compacted: bool = False) -> None:
        with self._io_lock:
            if not messages and self._persisted_count == 0:
                return
            self._ensure_meta_written()
            prefix_changed = len(messages) < self._persisted_count or any(
                _message_fingerprint(messages[i]) != self._persisted_hashes[i]
                for i in range(self._persisted_count)
            )
            if compacted or prefix_changed:
                self.steering_indices.clear()
                rec: dict[str, Any] = {"type": "compaction", "messages": messages}
                if self.cell_meta or self.steering_indices:
                    rec["ui_meta"] = {
                        "cell_meta": self.cell_meta,
                        "steering_indices": sorted(self.steering_indices),
                    }
                    self._persisted_ui_meta = (
                        copy.deepcopy(self.cell_meta),
                        tuple(sorted(self.steering_indices)),
                    )
                self._append_record(rec)
                self._persisted_count = len(messages)
                self._persisted_hashes = [_message_fingerprint(m) for m in messages]
                return

            new_msgs = messages[self._persisted_count :]
            if new_msgs:
                lines_list: list[str] = []
                for offset, msg in enumerate(new_msgs):
                    rec = {"type": "message", "message": msg}
                    if (self._persisted_count + offset) in self.steering_indices:
                        rec["ui_meta"] = {"is_steering": True}
                    lines_list.append(json.dumps(rec, ensure_ascii=False) + "\n")
                with self.jsonl_path.open("a", encoding="utf-8") as f:
                    f.write("".join(lines_list))
                self._persisted_hashes.extend(_message_fingerprint(m) for m in new_msgs)
            self._persisted_count = len(messages)

    def record_cell_meta(self, tool_call_id: str, *, ok: bool, duration_s: float) -> None:
        if tool_call_id:
            existing = dict(self.cell_meta.get(tool_call_id) or {})
            existing["ok"] = bool(ok)
            existing["duration_s"] = float(duration_s)
            self.cell_meta[tool_call_id] = existing

    def record_steering(self, message_index: int) -> None:
        if message_index >= 0:
            self.steering_indices.add(message_index)

    def save_ui_meta(self) -> None:
        with self._io_lock:
            snap = (copy.deepcopy(self.cell_meta), tuple(sorted(self.steering_indices)))
            if snap == self._persisted_ui_meta:
                return
            self._ensure_meta_written()
            self._append_record(
                {
                    "type": "ui_meta",
                    "cell_meta": self.cell_meta,
                    "steering_indices": sorted(self.steering_indices),
                }
            )
            self._persisted_ui_meta = snap

    def save_usage(self, usage: dict[str, int]) -> None:
        with self._io_lock:
            self._ensure_meta_written()
            self.last_usage = dict(usage)
            self._append_record({"type": "usage", "usage": self.last_usage})
