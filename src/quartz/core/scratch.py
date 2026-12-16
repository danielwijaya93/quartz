"""Per-session scratch directory resolution, stats, and cleanup."""

from __future__ import annotations

import contextlib
import os
import shutil
from pathlib import Path

__all__ = [
    "SCRATCH_DIR_ENV",
    "SCRATCH_ROOT_ENV",
    "clear_scratch_dir",
    "format_scratch_size",
    "scratch_root",
    "scratch_stats",
    "session_scratch_dir",
]

SCRATCH_ROOT_ENV = "QUARTZ_SCRATCH_ROOT"
SCRATCH_DIR_ENV = "QUARTZ_SCRATCH_DIR"


def scratch_root() -> Path:
    """Return the base directory holding per-session scratch folders.

    Honors ``$QUARTZ_SCRATCH_ROOT`` when set; otherwise defaults to
    ``~/.quartz/scratch``.
    """
    override = os.environ.get(SCRATCH_ROOT_ENV, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".quartz" / "scratch").resolve()


def session_scratch_dir(session_id: str, *, create: bool = False) -> Path:
    """Return the scratch directory for ``session_id`` (optionally creating it)."""
    cleaned = session_id.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or cleaned in (".", ".."):
        raise ValueError(f"Invalid session_id for scratch directory: {session_id!r}")
    root = scratch_root()
    path = (root / cleaned).resolve()
    if path.parent != root:
        raise ValueError(f"Session scratch path escapes scratch root: {session_id!r}")
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def scratch_stats(path: Path) -> tuple[int, int]:
    """Return ``(file_count, total_bytes)`` for ``path`` (``(0, 0)`` if absent)."""
    if not path.exists():
        return 0, 0
    file_count = 0
    total_bytes = 0
    for root, _dirs, files in os.walk(path):
        root_path = Path(root)
        for name in files:
            file_count += 1
            with contextlib.suppress(OSError):
                total_bytes += (root_path / name).stat().st_size
    return file_count, total_bytes


def clear_scratch_dir(path: Path) -> int:
    """Remove all files and subdirectories inside ``path``.

    Returns the number of top-level entries removed. Leaves ``path`` itself
    absent if it did not exist, or empty if it did.
    """
    if not path.exists():
        return 0
    removed = 0
    for entry in list(path.iterdir()):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink(missing_ok=True)
        removed += 1
    return removed


def format_scratch_size(num_bytes: int) -> str:
    """Format a byte count compactly for `/scratch` output."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    value = float(num_bytes)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024.0
        if value < 1024.0 or unit == "TB":
            return f"{value:.1f} {unit}"
    return f"{num_bytes} B"
