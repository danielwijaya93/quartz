"""Stateless JSONL session parser and FTS5 query builder for ``SessionIndex``."""

from __future__ import annotations

import dataclasses
import os
import re
from pathlib import Path
from typing import Any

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

_MAX_FTS_CONTENT_CHARS = 256 * 1024
_ORIGIN_CLI = "cli"
_ORIGIN_CHANNEL = "channel"
_ORIGINS = frozenset({_ORIGIN_CLI, _ORIGIN_CHANNEL})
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
    prev_file_size: int = 0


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
    prev_file_size: int = 0


@dataclasses.dataclass(frozen=True)
class _CachedFileMeta:
    mtime_ns: int
    file_size: int
    inode: int
    rowid: int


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


def _normalize_meta(fields: dict[str, Any], *, cwd: str | None, origin: str, name: str) -> tuple[str | None, str, str]:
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
    """One-pass session record accumulator shared by the full and tail parses."""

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
        self._seen_user_message = False

    def _note_first_user_message(self, msg: Any) -> None:
        # Sessions created by a channel gateway before origins were stamped
        # carry `origin="cli"` in meta but open with a `[channel:...]` user
        # message. Detect that so legacy channel sessions re-index as channel
        # instead of leaking into the terminal's resume-latest pick.
        if self._seen_user_message:
            return
        if not isinstance(msg, dict) or msg.get("role") != "user":
            return
        self._seen_user_message = True
        text = content_to_text(msg.get("content", "")).strip()
        if text.startswith("[channel:"):
            self.origin = _ORIGIN_CHANNEL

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
            self.cwd, self.origin, self.name = _normalize_meta(fields, cwd=self.cwd, origin=self.origin, name=self.name)

    def absorb_patch(self, record: dict[str, Any]) -> None:
        fields = meta_fields(record)
        if fields is None:
            return
        if self.tail:
            self.meta_patches.update(fields)
            return
        self.cwd, self.origin, self.name = _normalize_meta(fields, cwd=self.cwd, origin=self.origin, name=self.name)

    def absorb_message(self, record: dict[str, Any]) -> None:
        self.message_count += 1
        msg = record.get("message")
        if not self.tail:
            self._note_first_user_message(msg)
        self.absorb_preview(msg)
        self.absorb_content(msg)

    def absorb_compaction(self, record: dict[str, Any]) -> None:
        raw = record.get("messages")
        compacted = raw if isinstance(raw, list) else (raw if raw is not None else ())
        self.message_count = len(compacted)
        self.last_user_preview = ""
        self.chunks.clear()
        self.total_chars = 0
        for msg in compacted:
            self._note_first_user_message(msg)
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
    raw_tail = read_tail_bytes(jsonl_path, prev_size, max_bytes=max(0, st.st_size - prev_size))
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
        prev_file_size=prev_size,
    )


def build_fts_query(raw_query: str) -> str | None:
    """Convert arbitrary user text into a safe FTS5 MATCH expression, or ``None`` if empty."""
    tokens = _TOKEN_RE.findall(raw_query.strip())
    if not tokens:
        return None
    # Cap token count so pathological inputs cannot produce massive FTS5 plans.
    limited = tokens[:16]
    return " AND ".join(f'"{tok}"*' for tok in limited)
