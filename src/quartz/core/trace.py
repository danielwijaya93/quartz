"""Lightweight, strictly out-of-band IPython cell execution tracing.

Appends one compact JSON line per executed cell to ``~/.quartz/traces/cells.jsonl``
(or ``$QUARTZ_TRACE_FILE`` when set) with size-based ``.1`` rotation. Tracing never
alters LLM messages, tool responses, or token usage, and all I/O is best-effort so
it never raises or slows down a turn.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import json
import os
import re
import threading
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from quartz.kernel.pycheck import extract_helper_calls_from_ast

__all__ = [
    "TRACE_FILE_ENV",
    "CellTraceEntry",
    "close_trace_writer",
    "default_trace_path",
    "extract_error_type",
    "extract_helper_calls",
    "read_cell_traces",
    "record_cell_trace",
    "truncate_preview",
]

TRACE_FILE_ENV = "QUARTZ_TRACE_FILE"
DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_PREVIEW_CHARS = 200

_WRITE_LOCK = threading.Lock()


@dataclasses.dataclass(slots=True)
class _TraceWriter:
    path: Path
    pid: int
    fd: int
    size: int


_ACTIVE_WRITER: _TraceWriter | None = None

_WHITESPACE_RE = re.compile(r"\s+")
_ERROR_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Interrupt|Exit|Warning))\b")


@dataclasses.dataclass(frozen=True, slots=True)
class CellTraceEntry:
    """One recorded IPython cell execution trace."""

    ts: float
    session_id: str | None
    run_id: str | None
    cell_id: str
    duration_ms: float
    ok: bool
    error_type: str | None
    helpers: tuple[str, ...]
    stdout_preview: str
    stderr_preview: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "cell_id": self.cell_id,
            "duration_ms": self.duration_ms,
            "ok": self.ok,
            "error_type": self.error_type,
            "helpers": list(self.helpers),
            "stdout_preview": self.stdout_preview,
            "stderr_preview": self.stderr_preview,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CellTraceEntry | None:
        try:
            raw_helpers = raw.get("helpers") or ()
            helpers = tuple(str(h) for h in raw_helpers if isinstance(h, str))
            session_id = raw.get("session_id")
            run_id = raw.get("run_id")
            error_type = raw.get("error_type")
            return cls(
                ts=float(raw["ts"]),
                session_id=str(session_id) if session_id is not None else None,
                run_id=str(run_id) if run_id is not None else None,
                cell_id=str(raw.get("cell_id", "")),
                duration_ms=float(raw.get("duration_ms", 0.0)),
                ok=bool(raw.get("ok", False)),
                error_type=str(error_type) if error_type is not None else None,
                helpers=helpers,
                stdout_preview=str(raw.get("stdout_preview", "")),
                stderr_preview=str(raw.get("stderr_preview", "")),
            )
        except KeyError, TypeError, ValueError:
            return None


def truncate_preview(text: str, max_chars: int = DEFAULT_PREVIEW_CHARS) -> str:
    """Collapse whitespace to a single line and truncate to ``<= max_chars``."""
    if not text or max_chars <= 0:
        return ""
    single = _WHITESPACE_RE.sub(" ", text).strip()
    if len(single) <= max_chars:
        return single
    if max_chars <= 3:
        return single[:max_chars]
    return single[: max_chars - 3] + "..."


def extract_error_type(stderr: str) -> str | None:
    """Best-effort extraction of an exception/error type name from cell stderr."""
    if not stderr:
        return None
    for line in reversed(stderr.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        match = _ERROR_LINE_RE.match(stripped)
        if match:
            return match.group(1)
        if ":" in stripped:
            head = stripped.split(":", 1)[0].strip()
            if head.isidentifier():
                return head
        break
    return "CellError"


def extract_helper_calls(code: str) -> tuple[str, ...]:
    """Fast, best-effort AST scan returning unique sorted helper names called in ``code``.

    Recognizes built-in Quartz helpers (``read``, ``edit``, ``write``, ``bash``,
    ``grep``, ``glob``, ``find``, ``ls``, ``rg``, etc.), ``mcp_*`` functions, and
    attribute chains rooted at ``mcp`` (e.g., ``mcp.server.tool``). Gracefully
    returns ``()`` on empty input or syntax errors.
    """
    if not code or not code.strip():
        return ()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", category=SyntaxWarning)
            tree = ast.parse(code, "<ipython>", "exec")
    except SyntaxError, ValueError, TypeError:
        return ()
    return extract_helper_calls_from_ast(tree)


def default_trace_path() -> Path:
    """Return the default trace JSONL path (``~/.quartz/traces/cells.jsonl``).

    Honors ``$QUARTZ_TRACE_FILE`` when set.
    """
    override = os.environ.get(TRACE_FILE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".quartz" / "traces" / "cells.jsonl"


def _close_writer_locked() -> None:
    global _ACTIVE_WRITER
    writer, _ACTIVE_WRITER = _ACTIVE_WRITER, None
    if writer is not None:
        with contextlib.suppress(OSError):
            os.close(writer.fd)


def close_trace_writer() -> None:
    """Close the cached persistent trace file descriptor, if any."""
    with _WRITE_LOCK:
        _close_writer_locked()


def _open_writer_locked(path: Path) -> _TraceWriter:
    global _ACTIVE_WRITER
    _close_writer_locked()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        size = os.fstat(fd).st_size
    except OSError:
        os.close(fd)
        raise
    writer = _TraceWriter(path=path, pid=os.getpid(), fd=fd, size=size)
    _ACTIVE_WRITER = writer
    return writer


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    total = len(data)
    while written < total:
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("Short write to trace file")
        written += n


def record_cell_trace(
    entry: CellTraceEntry,
    *,
    trace_path: Path | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> bool:
    """Append ``entry`` to the JSONL trace file with size-based ``.1`` rotation.

    Uses a persistent append fd with in-memory byte tracking to avoid per-cell
    ``mkdir``/``exists``/``stat``/``open``/``close`` syscalls. Best-effort and
    thread-safe: never raises; returns ``True`` on success and ``False`` on any
    I/O or serialization failure.
    """
    path = trace_path if trace_path is not None else default_trace_path()
    try:
        line = json.dumps(entry.to_dict(), separators=(",", ":"), ensure_ascii=False) + "\n"
        encoded = line.encode("utf-8")
    except TypeError, ValueError:
        return False

    try:
        with _WRITE_LOCK:
            pid = os.getpid()
            writer = _ACTIVE_WRITER
            if writer is None or writer.path != path or writer.pid != pid:
                writer = _open_writer_locked(path)
            if max_bytes > 0 and writer.size > 0 and writer.size + len(encoded) > max_bytes:
                _close_writer_locked()
                backup = path.with_name(path.name + ".1")
                os.replace(path, backup)
                writer = _open_writer_locked(path)
            _write_all_fd(writer.fd, encoded)
            writer.size += len(encoded)
        return True
    except OSError:
        with _WRITE_LOCK:
            _close_writer_locked()
        return False


def _iter_lines_reversed(path: Path, chunk_size: int = 65_536) -> Iterator[str]:
    """Yield decoded lines from ``path`` in reverse order (last line first)."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        carry = b""
        while pos > 0:
            read_size = min(chunk_size, pos)
            pos -= read_size
            fh.seek(pos)
            chunk = fh.read(read_size) + carry
            lines = chunk.split(b"\n")
            carry = lines[0]
            for raw_line in reversed(lines[1:]):
                if raw_line:
                    yield raw_line.decode("utf-8", errors="replace")
        if carry:
            yield carry.decode("utf-8", errors="replace")


def read_cell_traces(
    *,
    trace_path: Path | None = None,
    limit: int = 20,
    session_id: str | None = None,
    errors_only: bool = False,
    slow_ms: float | None = None,
) -> list[CellTraceEntry]:
    """Read recent matching cell traces in **newest-first** order.

    Reads from the tail of the JSONL file so small ``limit`` queries remain fast
    even on large logs. Best-effort: returns ``[]`` if the file does not exist
    or cannot be read, and skips malformed lines.
    """
    if limit <= 0:
        return []
    path = trace_path if trace_path is not None else default_trace_path()
    if not path.exists():
        return []

    results: list[CellTraceEntry] = []
    try:
        for line in _iter_lines_reversed(path):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                raw = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue
            entry = CellTraceEntry.from_dict(raw)
            if entry is None:
                continue
            if session_id is not None and entry.session_id != session_id:
                continue
            if errors_only and entry.ok:
                continue
            if slow_ms is not None and entry.duration_ms < slow_ms:
                continue
            results.append(entry)
            if len(results) >= limit:
                break
    except OSError:
        return results
    return results
