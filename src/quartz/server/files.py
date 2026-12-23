"""Workspace file upload, listing, download, and directory browsing for `quartz serve`."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import mimetypes
import os
import re
import tempfile
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import quote

from quartz.core.session import Session
from quartz.media import IMAGE_MIME_TYPES
from quartz.server.types import (
    DirectoryBrowseListing,
    DirectoryItem,
    UploadedFilePayload,
    WorkspaceFileEntry,
    WorkspaceFilesListing,
)

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
)
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_HTML_SUFFIXES = frozenset({".html", ".htm"})
_SVG_SUFFIXES = frozenset({".svg"})
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB


def is_previewable_suffix(suffix: str) -> bool:
    """Return True if a file suffix can be rendered inline in the preview modal."""
    ext = suffix.lower()
    return ext in _HTML_SUFFIXES or ext in _SVG_SUFFIXES or ext in IMAGE_MIME_TYPES


def guess_server_mime_type(name: str, suffix: str | None = None) -> str:
    """Resolve a MIME type for HTTP serving, including SVG and multimodal images."""
    ext = (suffix if suffix is not None else Path(name).suffix).lower()
    if ext in _SVG_SUFFIXES:
        return "image/svg+xml"
    return IMAGE_MIME_TYPES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"


def preview_url_for_rel_path(term_id: str, rel_path: str, suffix: str) -> str | None:
    """Build the inline preview URL for a workspace-relative path when previewable."""
    if not is_previewable_suffix(suffix):
        return None
    return f"/api/terminals/{term_id}/preview/{quote(rel_path, safe='/')}"


def download_url_for_rel_path(term_id: str, rel_path: str) -> str:
    """Build the attachment download URL for a workspace-relative path."""
    return f"/api/terminals/{term_id}/files/download?path={quote(rel_path, safe='')}"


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

    def to_dict(self, term_id: str) -> UploadedFilePayload:
        return {
            "name": self.name,
            "rel_path": self.rel_path,
            "size": self.size,
            "mime_type": self.mime_type,
            "is_image": self.is_image,
            "is_html": self.is_html,
            "download_url": download_url_for_rel_path(term_id, self.rel_path),
            "preview_url": (
                preview_url_for_rel_path(term_id, self.rel_path, Path(self.rel_path).suffix)
                if (self.is_html or self.is_image or Path(self.rel_path).suffix.lower() in _SVG_SUFFIXES)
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


def _prepare_uploads_dir(cwd: Path) -> tuple[Path, Path]:
    root = cwd.resolve()
    uploads_dir = root / ".quartz" / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    resolved_uploads = uploads_dir.resolve()
    if not resolved_uploads.is_relative_to(root):
        raise ValueError("Uploads directory escapes workspace root")
    return root, resolved_uploads


def _finalize_uploaded_temp_file(
    root: Path,
    uploads_dir: Path,
    tmp_path: Path,
    filename: str,
    size: int,
) -> UploadedFile:
    safe_name = sanitize_filename(filename)
    dest = uploads_dir / safe_name
    if dest.exists():
        dest = uploads_dir / f"{dest.stem}-{uuid.uuid4().hex[:6]}{dest.suffix}"
    os.replace(tmp_path, dest)
    rel_path = dest.relative_to(root).as_posix()
    suffix = dest.suffix.lower()
    mime_type = guess_server_mime_type(dest.name, suffix)
    return UploadedFile(
        name=dest.name,
        rel_path=rel_path,
        abs_path=dest,
        size=size,
        mime_type=mime_type,
        is_image=suffix in IMAGE_MIME_TYPES,
        is_html=suffix in _HTML_SUFFIXES,
    )


def save_uploaded_file(cwd: Path, filename: str, data: bytes) -> UploadedFile:
    """Persist an uploaded file under `<cwd>/.quartz/uploads/`."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(f"File exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB limit")

    root, uploads_dir = _prepare_uploads_dir(cwd)
    fd, tmp_name = tempfile.mkstemp(prefix=".upload-", suffix=".tmp", dir=uploads_dir)
    tmp_path = Path(tmp_name)
    renamed = False
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        uploaded = _finalize_uploaded_temp_file(root, uploads_dir, tmp_path, filename, len(data))
        renamed = True
        return uploaded
    finally:
        if not renamed:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


async def save_uploaded_stream(
    cwd: Path,
    filename: str,
    read_chunk: Callable[[int], Awaitable[bytes]],
    *,
    max_bytes: int = MAX_UPLOAD_BYTES,
    chunk_size: int = 1024 * 1024,
) -> UploadedFile:
    """Stream uploaded chunks to a temp file and atomically rename under `<cwd>/.quartz/uploads/`."""
    root, uploads_dir = await asyncio.to_thread(_prepare_uploads_dir, cwd)

    def _open_temp() -> tuple[Path, int]:
        fd, tmp_name = tempfile.mkstemp(prefix=".upload-", suffix=".tmp", dir=uploads_dir)
        return Path(tmp_name), fd

    tmp_path, fd = await asyncio.to_thread(_open_temp)
    renamed = False
    total_bytes = 0
    fh = os.fdopen(fd, "wb")
    try:
        while True:
            chunk = await read_chunk(chunk_size)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise ValueError(f"File exceeds {max_bytes // (1024 * 1024)} MiB limit")
            await asyncio.to_thread(fh.write, chunk)
        await asyncio.to_thread(fh.close)
        uploaded = await asyncio.to_thread(
            _finalize_uploaded_temp_file, root, uploads_dir, tmp_path, filename, total_bytes
        )
        renamed = True
        return uploaded
    finally:
        if not fh.closed:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(fh.close)
        if not renamed:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(tmp_path.unlink, True)


def _describe_resolved_file(root: Path, resolved: Path, term_id: str) -> WorkspaceFileEntry:
    rel_path = resolved.relative_to(root).as_posix()
    stat = resolved.stat()
    is_dir = resolved.is_dir()
    suffix = resolved.suffix.lower()
    is_image = (not is_dir) and (suffix in IMAGE_MIME_TYPES)
    is_html = (not is_dir) and (suffix in _HTML_SUFFIXES)
    mime_type = "inode/directory" if is_dir else guess_server_mime_type(resolved.name, suffix)
    return {
        "name": resolved.name,
        "rel_path": rel_path,
        "is_dir": is_dir,
        "size": 0 if is_dir else stat.st_size,
        "mtime": stat.st_mtime,
        "mime_type": mime_type,
        "is_image": is_image,
        "is_html": is_html,
        "download_url": None if is_dir else download_url_for_rel_path(term_id, rel_path),
        "preview_url": None if is_dir else preview_url_for_rel_path(term_id, rel_path, suffix),
    }


def describe_workspace_file(cwd: Path, path: Path, term_id: str) -> WorkspaceFileEntry:
    """Return UI-friendly metadata for a single file or directory inside `cwd`."""
    return _describe_resolved_file(cwd.resolve(), path.resolve(), term_id)


def list_workspace_files(
    cwd: Path,
    term_id: str,
    *,
    subpath: str = "",
    limit: int = 200,
) -> WorkspaceFilesListing:
    """List directory entries under `cwd / subpath`."""
    root = cwd.resolve()
    target_dir = resolve_workspace_path(root, subpath) if subpath.strip() else root
    if not target_dir.is_dir():
        raise FileNotFoundError(f"Directory not found: {subpath!r}")

    entries: list[WorkspaceFileEntry] = []
    with os.scandir(target_dir) as it:
        for entry in it:
            if entry.name in _SKIP_DIRS:
                continue
            try:
                resolved = Path(entry.path).resolve()
                entries.append(_describe_resolved_file(root, resolved, term_id))
            except OSError, ValueError:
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
) -> list[DirectoryItem]:
    """Return unique existing recent workspace directories from Quartz's session history."""
    rows, _ = Session.list_all(limit=100, sessions_dir=sessions_dir)
    seen: set[str] = set()
    workspaces: list[DirectoryItem] = []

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


def browse_directories(path: str | None = None, *, limit: int = 200) -> DirectoryBrowseListing:
    """List subdirectories of `path` (default: user home) for the workspace picker."""
    target = Path(path).expanduser().resolve() if path and path.strip() else Path.home().resolve()
    if not target.is_dir():
        raise FileNotFoundError(f"Directory not found: {target}")

    dirs: list[DirectoryItem] = []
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
