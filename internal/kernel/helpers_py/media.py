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


_MAX_MEDIA_BYTES = 10 * 1024 * 1024


def view_image(path: str) -> str:
    """Attach an image file from disk so the model can inspect it on the next step."""
    try:
        from quartz.media import load_image_file

        att = load_image_file(Path(path))
        _record_cell_image({"mime_type": att.mime_type, "data": att.data_b64, "modality": "image", "label": att.label})
        return f"Attached {att.label} ({att.mime_type}) for viewing"
    except ImportError:
        import base64

        p = Path(path).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"No such file: {path}")
        size = p.stat().st_size
        if size > _MAX_MEDIA_BYTES:
            raise ValueError(f"Image too large ({size} bytes; max {_MAX_MEDIA_BYTES} bytes): {path}")
        mime = _guess_mime_type(p)
        data = base64.b64encode(p.read_bytes()).decode("ascii")
        _record_cell_image({"mime_type": mime, "data": data, "modality": "image", "label": p.name})
        return f"Attached {p.name} ({mime}) for viewing"


def view_media(path: str) -> str:
    """Attach an image, audio, video, or PDF file from disk so a multimodal model can inspect it."""
    try:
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
    except ImportError:
        import base64

        p = Path(path).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"No such file: {path}")
        size = p.stat().st_size
        if size > _MAX_MEDIA_BYTES:
            raise ValueError(f"Media too large ({size} bytes; max {_MAX_MEDIA_BYTES} bytes): {path}")
        mime = _guess_mime_type(p)
        modality = mime.split("/", 1)[0] if "/" in mime else "media"
        data = base64.b64encode(p.read_bytes()).decode("ascii")
        _record_cell_image({"mime_type": mime, "data": data, "modality": modality, "label": p.name})
        return f"Attached {p.name} ({modality}, {mime}) for inspection"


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
