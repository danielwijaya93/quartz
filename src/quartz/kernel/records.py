"""Session JSONL record codec for Quartz conversation logs.

One module owns the on-disk session-log schema. Every reader of a `.jsonl`
session file goes through here so record kinds, corrupt-line handling, and
decode semantics live in exactly one place.

Record kinds (the `type` field of each line):

- `meta`        first line; session fields (`id`, `cwd`, `created_at`, ...)
- `meta_patch`  `patch` dict applied over the session fields
- `message`     `message` dict (chat message), optional `ui_meta`
- `compaction`  `messages` list replacing the transcript, optional `ui_meta`
- `ui_meta`     `cell_meta` / `steering_indices`
- `usage`       `usage` dict of integer counters

How a record's fields normalize (blank strings, unknown origins) is left to each
reader: they have different reasons to care, and forcing one policy would change
behavior in at least one of them.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

__all__ = [
    "COMPACTION",
    "MESSAGE",
    "META",
    "META_PATCH",
    "UI_META",
    "USAGE",
    "decode_line",
    "decode_lines",
    "encode_record",
    "is_record",
    "iter_file_records",
    "meta_fields",
    "read_tail_bytes",
    "type_of",
]

META = "meta"
META_PATCH = "meta_patch"
MESSAGE = "message"
COMPACTION = "compaction"
UI_META = "ui_meta"
USAGE = "usage"


def is_record(raw: Any) -> bool:
    """Whether *raw* looks like a session record (a JSON object)."""
    return isinstance(raw, dict)


def type_of(record: dict[str, Any]) -> str:
    """The `type` of a session record, or `""` when absent/not a string."""
    rtype = record.get("type")
    return rtype if isinstance(rtype, str) else ""


def encode_record(record: dict[str, Any]) -> str:
    """Serialize one session record to a JSONL line (no trailing newline)."""
    return json.dumps(record, ensure_ascii=False)


def decode_line(line: str) -> dict[str, Any] | None:
    """Parse one JSONL line into a record, or `None` if blank/garbled/non-object."""
    stripped = line.strip()
    if not stripped:
        return None
    try:
        raw = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return raw if is_record(raw) else None


def decode_lines(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Yield every valid session record from JSONL *lines*, skipping blank/garbled ones."""
    for line in lines:
        record = decode_line(line)
        if record is not None:
            yield record


def read_tail_bytes(path: Path, offset: int, max_bytes: int | None = None) -> bytes | None:
    """Bytes of *path* at and past *offset* (capped at *max_bytes* if given), or `None` if unreadable.

    An empty tail (offset already at EOF) is `b""`, never `None`.
    """
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            if max_bytes is not None:
                return handle.read(max(0, max_bytes))
            return handle.read()
    except OSError:
        return None


def iter_file_records(path: Path) -> Iterator[dict[str, Any]]:
    """Yield every valid session record in the file at *path*.

    Missing files and read errors yield nothing instead of raising, which
    matches what session listings need: a vanished log is an empty entry,
    not a failure.
    """
    try:
        with path.open("r", encoding="utf-8") as handle:
            yield from decode_lines(handle)
    except OSError:
        return


def meta_fields(record: dict[str, Any]) -> dict[str, Any] | None:
    """Session fields carried by *record*, or `None` if it carries none.

    `meta` carries its fields directly; `meta_patch` carries them under
    `patch`. Every other record kind carries nothing.
    """
    rtype = type_of(record)
    if rtype == META:
        return record
    if rtype == META_PATCH:
        patch = record.get("patch")
        return patch if isinstance(patch, dict) else None
    return None
