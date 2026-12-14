"""JSONL session persistence for Quartz conversations."""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
import uuid
import warnings
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from quartz.core.session_codec import (
    _ORIGINS,
    _SESSION_FACTS_CACHE,
    _SESSION_FACTS_LOCK,
    _SESSION_FACTS_MAX,
    _absorb_load_record,
    _absorb_record,
    _Facts,
    _resolve_session_jsonl,
    _SessionFacts,
)
from quartz.core.session_codec import (
    ORIGIN_CLI as ORIGIN_CLI,
)
from quartz.core.session_codec import (
    repair_dangling_tool_calls as repair_dangling_tool_calls,
)
from quartz.kernel.records import decode_line

logger = logging.getLogger(__name__)


def default_sessions_dir() -> Path:
    env_dir = os.getenv("SESSION_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".quartz" / "sessions").resolve()


def _new_session_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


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
        # The provider/model/effort this session runs on, persisted in meta so a
        # resume restores its own triple instead of whatever the global default
        # has become since. ``None`` on logs written before this existed.
        self.provider: str | None = None
        self.model: str | None = None
        self.effort: str | None = None
        self.todos: list[dict[str, str]] = []
        self._seen_todo_meta: bool = False
        self._persisted_count = 0
        self._persisted_ids: list[int] = []
        self._pending_meta: dict[str, Any] | None = None
        self._io_lock = threading.RLock()
        self.last_usage: dict[str, int] | None = None
        self.cell_meta: dict[str, dict[str, Any]] = {}
        self.steering_indices: set[int] = set()
        self._persisted_ui_meta: tuple[dict[str, dict[str, Any]], tuple[int, ...]] = ({}, ())

    @classmethod
    def create(
        cls,
        cwd: Path,
        sessions_dir: Path | None = None,
        *,
        origin: str = ORIGIN_CLI,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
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
        for field, value in (("provider", provider), ("model", model), ("effort", effort)):
            if isinstance(value, str) and value.strip():
                cleaned = value.strip()
                setattr(session, field, cleaned)
                session._pending_meta[field] = cleaned
        return session

    def _update_meta_fields(self, patch: dict[str, Any]) -> None:
        """Update fields in pending meta or append one atomic `meta_patch` record to JSONL."""
        if not patch:
            return
        with self._io_lock:
            if self._pending_meta is not None:
                for key, value in patch.items():
                    if value is None:
                        self._pending_meta.pop(key, None)
                    else:
                        self._pending_meta[key] = value
            if not self.jsonl_path.is_file():
                return
            self._append_record({"type": "meta_patch", "patch": dict(patch)})
            with _SESSION_FACTS_LOCK:
                _SESSION_FACTS_CACHE.pop(str(self.jsonl_path), None)

    def _update_meta_field(self, key: str, value: Any) -> None:
        """Update a field in pending meta or append an O(1) `meta_patch` record to JSONL."""
        self._update_meta_fields({key: value})

    def set_progress_every(self, value: int | None) -> None:
        """Persist or clear this session's progress_every override in meta and JSONL."""
        if value is not None:
            from quartz.settings import validate_progress_every

            if isinstance(value, bool) or not isinstance(value, int) or not validate_progress_every(value):
                raise ValueError("progress_every must be an integer between 0 and 1,000.")
        self.progress_every = value
        self._update_meta_field("progress_every", value)

    def set_model_config(
        self,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
    ) -> None:
        """Persist (parts of) this session's provider/model/effort triple in meta.

        ``None`` fields are left unchanged, so callers can stamp a full resolved
        triple at startup or patch just the effort from ``/effort``. Provider and
        model must be non-empty when given; effort may be any string.
        """
        patch: dict[str, Any] = {}
        for field, value in (("provider", provider), ("model", model), ("effort", effort)):
            if value is None:
                continue
            if not isinstance(value, str) or (field != "effort" and not value.strip()):
                raise ValueError(f"session {field} must be a non-empty string.")
            cleaned = value.strip()
            setattr(self, field, cleaned)
            patch[field] = cleaned
        if patch:
            self._update_meta_fields(patch)

    def set_effort(self, effort: str) -> None:
        """Persist this session's reasoning effort (see `set_model_config`)."""
        self.set_model_config(effort=effort)

    def set_todos(self, todos: list[dict[str, str]]) -> list[dict[str, str]]:
        """Store the todo list and persist it in meta.

        Merge/normalization live in `quartz.core.todo.merge_todos`; this
        setter only stores the canonical result. An empty list clears it.
        """
        self.todos = [dict(item) for item in todos]
        self._seen_todo_meta = True
        self._update_meta_field("todos", self.todos if self.todos else None)
        return self.todos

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
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    _absorb_record(facts, rec)
        except OSError:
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
        from quartz.core.session_index import get_session_index

        idx = get_session_index(sessions_dir)
        if cwd is not None:
            rows = idx.list_for_cwd(root, cwd)
            return str(rows[0]["id"]) if rows else None
        rows, _ = idx.list_all(root, limit=1)
        return str(rows[0]["sessionId"]) if rows else None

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

        if not session._seen_todo_meta and not session.todos:
            from quartz.core.todo import todo_items_from_messages

            session.todos = todo_items_from_messages(messages)
        session._persisted_count = len(messages)
        session._persisted_ids = [id(m) for m in messages]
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
        if src.provider is not None or src.model is not None or src.effort is not None:
            forked.set_model_config(provider=src.provider, model=src.model, effort=src.effort)
        if getattr(src, "todos", None):
            forked.set_todos(src.todos)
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
            forked._persisted_ids = [id(m) for m in messages]
        if src.last_usage:
            forked.save_usage(src.last_usage)
        return forked, messages

    def _ensure_meta_written(self, *, sync: bool = True) -> None:
        with self._io_lock:
            if self._pending_meta is not None:
                self._append_record(self._pending_meta, sync=sync)
                self._pending_meta = None

    def _append_record(self, record: dict[str, Any], *, sync: bool = True) -> None:
        with self._io_lock, self.jsonl_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        if sync:
            self._sync_index()

    def _sync_index(self) -> None:
        """Write-through: fold this append into the SQLite index now, not on read.

        The index is derived state; failures here degrade to the one full sync
        on first read in a new process, so they must never break the append.
        """
        try:
            from quartz.core.session_index import get_session_index

            get_session_index(self.sessions_dir).sync_file(self.jsonl_path)
        except Exception:
            logger.debug("Session index write-through failed for %s", self.id, exc_info=True)

    def save_messages(self, messages: list[dict[str, Any]], compacted: bool = False) -> None:
        with self._io_lock:
            if not messages and self._persisted_count == 0:
                return
            self._ensure_meta_written(sync=False)
            # Append-only invariant: persisted dicts are never mutated in place
            # (compaction/repair build replacements), so identity of the prefix
            # detects rewrites without re-hashing the whole transcript per save.
            prefix_changed = len(messages) < self._persisted_count or any(
                id(messages[i]) != self._persisted_ids[i]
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
                self._persisted_ids = [id(m) for m in messages]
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
                self._sync_index()
                self._persisted_ids.extend(id(m) for m in new_msgs)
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

    def save_ui_meta(self, *, sync: bool = False) -> None:
        with self._io_lock:
            snap = (copy.deepcopy(self.cell_meta), tuple(sorted(self.steering_indices)))
            if snap == self._persisted_ui_meta:
                return
            self._ensure_meta_written(sync=False)
            self._append_record(
                {
                    "type": "ui_meta",
                    "cell_meta": self.cell_meta,
                    "steering_indices": sorted(self.steering_indices),
                },
                sync=sync,
            )
            self._persisted_ui_meta = snap

    def save_usage(self, usage: dict[str, int], *, sync: bool = False) -> None:
        with self._io_lock:
            self._ensure_meta_written(sync=False)
            self.last_usage = dict(usage)
            self._append_record({"type": "usage", "usage": self.last_usage}, sync=sync)
