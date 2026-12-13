"""Workspace file upload, listing, download, and directory browsing for `quartz serve`."""

from __future__ import annotations

import dataclasses
import mimetypes
import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

from quartz.core.session import Session
from quartz.media import IMAGE_MIME_TYPES

_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache",
})
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB


@dataclasses.dataclass(slots=True)
class UploadedFile:
    """Metadata for a file uploaded into a terminal workspace."""

    name: str
    rel_path: str
    abs_path: Path
    size: int
    mime_type: str
    is_image: bool
    is_html: bool

    def to_dict(self, term_id: str) -> dict[str, Any]:
        return {
            "name": self.name,
            "rel_path": self.rel_path,
            "size": self.size,
            "mime_type": self.mime_type,
            "is_image": self.is_image,
            "is_html": self.is_html,
            "download_url": f"/api/terminals/{term_id}/files/download?path={quote(self.rel_path, safe='')}",
            "preview_url": (
                f"/api/terminals/{term_id}/preview/{quote(self.rel_path, safe='/')}"
                if (self.is_html or self.is_image)
                else None
            ),
        }


def resolve_workspace_path(cwd: Path, target: str) -> Path:
    """Resolve `target` inside `cwd`, raising ValueError on path traversal."""
    root = cwd.resolve()
    raw = target.strip().lstrip("/") if not Path(target).is_absolute() else target.strip()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Path outside workspace: {target!r}")
    return resolved


def sanitize_filename(filename: str) -> str:
    """Return a filesystem-safe basename."""
    base = Path(filename or "upload.bin").name.strip()
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    if not cleaned:
        return "upload.bin"
    return cleaned[:120]


def save_uploaded_file(cwd: Path, filename: str, data: bytes) -> UploadedFile:
    """Persist an uploaded file under `<cwd>/.quartz/uploads/`."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(f"File exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB limit")

    root = cwd.resolve()
    uploads_dir = root / ".quartz" / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)

    safe_name = sanitize_filename(filename)
    dest = uploads_dir / safe_name
    if dest.exists():
        dest = uploads_dir / f"{dest.stem}-{uuid.uuid4().hex[:6]}{dest.suffix}"

    dest.write_bytes(data)
    rel_path = dest.relative_to(root).as_posix()
    suffix = dest.suffix.lower()
    mime_type = IMAGE_MIME_TYPES.get(suffix) or mimetypes.guess_type(dest.name)[0] or "application/octet-stream"
    return UploadedFile(
        name=dest.name,
        rel_path=rel_path,
        abs_path=dest,
        size=len(data),
        mime_type=mime_type,
        is_image=suffix in IMAGE_MIME_TYPES,
        is_html=suffix in {".html", ".htm"},
    )


def describe_workspace_file(cwd: Path, path: Path, term_id: str) -> dict[str, Any]:
    """Return UI-friendly metadata for a single file or directory inside `cwd`."""
    root = cwd.resolve()
    resolved = path.resolve()
    rel_path = resolved.relative_to(root).as_posix()
    stat = resolved.stat()
    is_dir = resolved.is_dir()
    suffix = resolved.suffix.lower()
    is_image = (not is_dir) and (suffix in IMAGE_MIME_TYPES)
    is_html = (not is_dir) and (suffix in {".html", ".htm"})
    mime_type = (
        "inode/directory"
        if is_dir
        else (IMAGE_MIME_TYPES.get(suffix) or mimetypes.guess_type(resolved.name)[0] or "application/octet-stream")
    )
    return {
        "name": resolved.name,
        "rel_path": rel_path,
        "is_dir": is_dir,
        "size": 0 if is_dir else stat.st_size,
        "mtime": stat.st_mtime,
        "mime_type": mime_type,
        "is_image": is_image,
        "is_html": is_html,
        "download_url": None if is_dir else f"/api/terminals/{term_id}/files/download?path={quote(rel_path, safe='')}",
        "preview_url": (
            f"/api/terminals/{term_id}/preview/{quote(rel_path, safe='/')}" if (is_html or is_image) else None
        ),
    }


def list_workspace_files(
    cwd: Path,
    term_id: str,
    *,
    subpath: str = "",
    limit: int = 200,
) -> dict[str, Any]:
    """List directory entries under `cwd / subpath`."""
    root = cwd.resolve()
    target_dir = resolve_workspace_path(root, subpath) if subpath.strip() else root
    if not target_dir.is_dir():
        raise FileNotFoundError(f"Directory not found: {subpath!r}")

    entries: list[dict[str, Any]] = []
    for child in target_dir.iterdir():
        if child.name in _SKIP_DIRS:
            continue
        try:
            entries.append(describe_workspace_file(root, child, term_id))
        except (OSError, ValueError):
            continue

    entries.sort(key=lambda item: (not item["is_dir"], -item["mtime"], item["name"].lower()))
    rel_dir = "" if target_dir == root else target_dir.relative_to(root).as_posix()
    parent = ""
    if target_dir != root and target_dir.parent != root:
        parent = target_dir.parent.relative_to(root).as_posix()
    return {
        "path": rel_dir,
        "parent": parent if target_dir != root else None,
        "entries": entries[:limit],
    }


def list_recent_workspaces(
    *,
    default_cwd: Path | None = None,
    sessions_dir: Path | None = None,
    limit: int = 15,
) -> list[dict[str, str]]:
    """Return unique existing recent workspace directories from Quartz's session history."""
    rows, _ = Session.list_all(limit=100, sessions_dir=sessions_dir)
    seen: set[str] = set()
    workspaces: list[dict[str, str]] = []

    def _add(raw_path: str) -> None:
        if not raw_path:
            return
        try:
            p = Path(raw_path).expanduser().resolve()
        except OSError:
            return
        key = str(p)
        if key in seen or not p.is_dir():
            return
        seen.add(key)
        workspaces.append({"name": p.name or key, "path": key})

    if default_cwd is not None:
        _add(str(default_cwd))
    for row in rows:
        if len(workspaces) >= limit:
            break
        cwd = str(row.get("cwd") or "")
        if cwd:
            _add(cwd)
    return workspaces[:limit]


def browse_directories(path: str | None = None, *, limit: int = 200) -> dict[str, Any]:
    """List subdirectories of `path` (default: user home) for the workspace picker."""
    target = Path(path).expanduser().resolve() if path and path.strip() else Path.home().resolve()
    if not target.is_dir():
        raise FileNotFoundError(f"Directory not found: {target}")

    dirs: list[dict[str, str]] = []
    for child in target.iterdir():
        if child.name.startswith(".") or child.name in _SKIP_DIRS:
            continue
        try:
            if child.is_dir():
                dirs.append({"name": child.name, "path": str(child.resolve())})
        except OSError:
            continue

    dirs.sort(key=lambda item: item["name"].lower())
    parent = str(target.parent) if target.parent != target else None
    return {
        "path": str(target),
        "parent": parent,
        "dirs": dirs[:limit],
    }
