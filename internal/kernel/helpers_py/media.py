"""Attachment helpers: images the model can see, files the user can download."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ._shared import (
    _format_file_size,
    _guess_mime_type,
    _record_cell_file,
    _record_cell_image,
)


def view_image(path: str) -> str:
    """Attach an image file from disk so the model can inspect it on the next step."""
    from quartz.media import load_image_file

    att = load_image_file(Path(path))
    _record_cell_image({"mime_type": att.mime_type, "data": att.data_b64, "modality": "image", "label": att.label})
    return f"Attached {att.label} ({att.mime_type}) for viewing"


def view_media(path: str) -> str:
    """Attach an image, audio, video, or PDF file from disk so a multimodal model can inspect it."""
    from quartz.media import load_media_file

    att = load_media_file(Path(path))
    _record_cell_image(
        {
            "mime_type": att.mime_type,
            "data": att.data_b64,
            "modality": att.resolved_modality,
            "label": att.label,
        }
    )
    return f"Attached {att.label} ({att.resolved_modality}, {att.mime_type}) for inspection"


def attach_file(path: str, label: str | None = None) -> str:
    """Attach any file from disk so the user can download or open it in the reply."""
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise FileNotFoundError(f"No such file: {path}")
    if p.is_dir():
        raise IsADirectoryError(f"Expected a file, got a directory: {path}")
    if not p.is_file():
        raise OSError(f"Not a regular file: {path}")
    size = p.stat().st_size
    name = label.strip() if label and label.strip() else p.name
    mime_type = _guess_mime_type(p)
    meta: dict[str, Any] = {
        "path": str(p),
        "name": name,
        "mime_type": mime_type,
        "size": size,
    }
    _record_cell_file(meta)
    return f"Attached {name} ({mime_type}, {_format_file_size(size)}) for download"
