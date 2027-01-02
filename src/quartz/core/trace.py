"""Lightweight, strictly out-of-band IPython cell execution tracing.

Appends one compact JSON line per executed cell to ``~/.quartz/traces/cells.jsonl``
(or ``$QUARTZ_TRACE_FILE`` when set) with size-based ``.1`` rotation. Tracing never
alters LLM messages, tool responses, or token usage, and all I/O is best-effort so
it never raises or slows down a turn.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import re
import threading
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any

__all__ = [
    "TRACE_FILE_ENV",
    "CellTraceEntry",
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

_KNOWN_HELPERS: frozenset[str] = frozenset(
    {
        "attach_file",
        "bash",
        "bash_jobs",
        "bash_kill",
        "bash_output",
        "call_mcp_tool",
        "discover_skills",
        "edit",
        "env_info",
        "find",
        "find_skills",
        "glob",
        "grep",
        "jobs",
        "kill_job",
        "ls",
        "now",
        "outline",
        "read",
        "rg",
        "scratch",
        "sh",
        "spawn",
        "update_todo",
        "view_image",
        "view_media",
        "wait_job",
        "write",
    }
)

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


def _mcp_attr_chain(node: ast.AST) -> str | None:
    """Return dotted ``mcp.*`` name for attribute/subscript calls rooted at ``mcp``."""
    parts: list[str] = []
    cur = node
    while True:
        if isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        elif isinstance(cur, ast.Subscript):
            if isinstance(cur.slice, ast.Constant) and isinstance(cur.slice.value, str):
                parts.append(cur.slice.value)
                cur = cur.value
            else:
                return None
        elif isinstance(cur, ast.Name):
            parts.append(cur.id)
            break
        else:
            return None
    parts.reverse()
    if len(parts) >= 2 and parts[0] == "mcp":
        return ".".join(parts)
    return None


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

    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            name = func.id
            if name in _KNOWN_HELPERS or name.startswith("mcp_"):
                found.add(name)
        elif isinstance(func, ast.Attribute):
            mcp_name = _mcp_attr_chain(func)
            if mcp_name is not None:
                found.add(mcp_name)
    return tuple(sorted(found))


def default_trace_path() -> Path:
    """Return the default trace JSONL path (``~/.quartz/traces/cells.jsonl``).

    Honors ``$QUARTZ_TRACE_FILE`` when set.
    """
    override = os.environ.get(TRACE_FILE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".quartz" / "traces" / "cells.jsonl"


def record_cell_trace(
    entry: CellTraceEntry,
    *,
    trace_path: Path | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> bool:
    """Append ``entry`` to the JSONL trace file with size-based ``.1`` rotation.

    Best-effort and thread-safe: never raises; returns ``True`` on success and
    ``False`` on any I/O or serialization failure.
    """
    path = trace_path if trace_path is not None else default_trace_path()
    try:
        line = json.dumps(entry.to_dict(), separators=(",", ":"), ensure_ascii=False) + "\n"
        encoded = line.encode("utf-8")
    except TypeError, ValueError:
        return False

    try:
        with _WRITE_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            if max_bytes > 0 and path.exists():
                size = path.stat().st_size
                if size > 0 and size + len(encoded) > max_bytes:
                    backup = path.with_name(path.name + ".1")
                    os.replace(path, backup)
            with open(path, "ab") as fh:
                fh.write(encoded)
        return True
    except OSError:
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
