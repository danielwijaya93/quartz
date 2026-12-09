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

_IMAGES_VAR: contextvars.ContextVar[list[dict[str, str]] | None] = contextvars.ContextVar(
    "quartz_images", default=None
)
_FILES_VAR: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "quartz_files", default=None
)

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


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    omitted = len(text) - limit
    return f"{text[:half]}\n... [{omitted} chars truncated] ...\n{text[-half:]}"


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
