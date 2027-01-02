"""Shared primitives for the built-in helper modules.

Path resolution and error hints, output truncation, size formatting, MIME
guessing, and the context-var sinks `view_image`/`attach_file` push into.
Nothing here knows about a specific tool.
"""

from __future__ import annotations

import contextvars
from pathlib import Path
from typing import Any

_IGNORE_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".tooling",
    ".next",
    "coverage",
}

_IMAGES_VAR: contextvars.ContextVar[list[dict[str, str]] | None] = contextvars.ContextVar("quartz_images", default=None)
_FILES_VAR: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar("quartz_files", default=None)

_EXTRA_MIME_TYPES: dict[str, str] = {
    ".apk": "application/vnd.android.package-archive",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".csv": "text/csv",
    ".md": "text/markdown",
    ".jsonl": "application/x-ndjson",
}


def _record_cell_image(img: dict[str, str]) -> None:
    sink = _IMAGES_VAR.get()
    if sink is not None:
        sink.append(img)


def _record_cell_file(file_meta: dict[str, Any]) -> None:
    sink = _FILES_VAR.get()
    if sink is not None:
        sink.append(file_meta)


def _format_file_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{size / (1024 * 1024 * 1024):.1f} GB"


def _guess_mime_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in _EXTRA_MIME_TYPES:
        return _EXTRA_MIME_TYPES[suffix]
    import mimetypes

    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _collapse_cr(text: str) -> str:
    """Keep what a terminal shows: text after the last non-empty CR per line (progress bars)."""
    if "\r" not in text:
        return text
    lines: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if "\r" in line:
            parts = line.split("\r")
            line = next((p for p in reversed(parts) if p != ""), "")
        lines.append(line)
    return "\n".join(lines)


def _count_lines(text: str) -> int:
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def _truncate(text: str, limit: int, *, full_path: str | None = None) -> str:
    """Truncate to ~`limit` chars keeping 1/3 head + 2/3 tail on line boundaries (oppi-style)."""
    if len(text) <= limit:
        return text
    head_budget = limit // 3
    tail_budget = limit - head_budget
    head_end = text.rfind("\n", 0, head_budget)
    if head_end < head_budget // 2:
        head_end = head_budget
    else:
        head_end += 1
    tail_anchor = len(text) - tail_budget
    tail_start = text.find("\n", tail_anchor)
    if tail_start == -1 or (tail_start - tail_anchor) > tail_budget // 2:
        tail_start = tail_anchor
    else:
        tail_start += 1
    head = text[:head_end]
    tail = text[tail_start:]
    omitted = max(0, tail_start - head_end)
    line_note = ""
    if "\n" in text:
        total_lines = _count_lines(text)
        first_omitted = _count_lines(head) + (1 if head.endswith("\n") or not head else 0)
        last_omitted = (
            total_lines
            - _count_lines(tail)
            + (0 if tail.startswith("\n") or (tail_start > 0 and text[tail_start - 1] == "\n") else 1)
        )
        line_note = f" (lines {first_omitted}-{max(first_omitted, last_omitted)} of {total_lines})"
    where = f"; full output saved to {full_path}; use read()/rg() to inspect" if full_path else ""
    sep = "" if not head or head.endswith("\n") else "\n"
    return f"{head}{sep}... [{omitted} chars truncated{line_note}{where}] ...\n{tail}"


def _closest_path_hint(p: Path) -> str:
    """Return a closest-sibling hint when `p` does not exist."""
    parent = p.parent
    if not parent.is_dir() or not p.name:
        return ""
    try:
        candidates = [entry.name for entry in parent.iterdir()]
    except OSError:
        return ""
    import difflib

    matches = difflib.get_close_matches(p.name, candidates, n=3, cutoff=0.5)
    if not matches:
        return ""
    return f" (did you mean: {', '.join(matches)}?)"


def _require_dir(path: str) -> Path:
    """Expand `path` and raise a clear error unless it is an existing directory."""
    p = Path(path).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"No such directory: {path}{_closest_path_hint(p)}")
    if not p.is_dir():
        raise NotADirectoryError(f"Not a directory: {path}")
    return p


def _resolve_with_cwd(path: str, cwd: str | Path | None) -> str:
    """Resolve a relative path against `cwd` when provided."""
    if cwd is None:
        return path
    expanded = Path(path).expanduser()
    if expanded.is_absolute():
        return str(expanded)
    return str(Path(cwd).expanduser() / expanded)
