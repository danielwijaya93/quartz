"""Clickable terminal artifact links and OSC 7501 artifact notifications."""

from __future__ import annotations

import base64
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote

from rich.style import Style
from rich.text import Text

from quartz.media import IMAGE_MIME_TYPES
from quartz.tui.palette import active_palette

__all__ = [
    "build_artifact_link",
    "emit_cell_artifacts",
    "format_artifact_size",
    "format_osc7501_artifact",
    "is_previewable_path",
]

_PREVIEWABLE_EXTRA_SUFFIXES = frozenset({".html", ".htm", ".svg"})


def format_artifact_size(size: int) -> str:
    """Format a byte count concisely for terminal display."""
    n = max(0, int(size))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        kb = n / 1024
        return f"{kb:.0f} KB" if kb >= 10 else f"{kb:.1f} KB"
    mb = n / (1024 * 1024)
    return f"{mb:.1f} MB"


def is_previewable_path(path: Path) -> bool:
    """Return True if a file can be previewed inline (HTML, SVG, or raster image)."""
    suffix = path.suffix.lower()
    return suffix in _PREVIEWABLE_EXTRA_SUFFIXES or suffix in IMAGE_MIME_TYPES


def format_osc7501_artifact(
    rel_path: str,
    *,
    name: str | None = None,
    mime_type: str | None = None,
    size: int = 0,
) -> str:
    """Build an OSC 7501 artifact metadata sequence for OSC 7501-aware terminal hosts (e.g. `herdr-core`)."""
    path_b64 = base64.b64encode(rel_path.encode("utf-8")).decode("ascii")
    parts = ["state=artifact", "app=quartz", f"path_b64={path_b64}"]
    cleaned_name = " ".join((name or "").split())
    if cleaned_name:
        name_b64 = base64.b64encode(cleaned_name.encode("utf-8")[:192]).decode("ascii")
        parts.append(f"name_b64={name_b64}")
    cleaned_mime = "".join(ch for ch in (mime_type or "") if ch.isalnum() or ch in "/+-._").strip()
    if cleaned_mime:
        parts.append(f"mime={cleaned_mime}")
    if size > 0:
        parts.append(f"size={int(size)}")
    return f"\x1b]7501;{';'.join(parts)}\x1b\\"


def build_artifact_link(
    file_meta: Mapping[str, Any],
    *,
    cwd: Path,
    served: bool | None = None,
) -> tuple[str, str, str | None]:
    """Return ``(label, uri, rel_path)`` for a cell file attachment.

    Under an OSC 7501 host (``QUARTZ_OSC7501=1``), workspace-relative files use
    virtual ``quartz-preview:`` / ``quartz-download:`` URIs that the host terminal
    resolves. In standard local terminals, links use ``file://`` URIs.
    """
    is_served = (os.environ.get("QUARTZ_OSC7501") == "1") if served is None else served
    raw_path = str(file_meta.get("path") or "").strip()
    resolved = Path(raw_path).expanduser().resolve()
    root = cwd.resolve()
    name = str(file_meta.get("name") or "").strip() or resolved.name
    rel_path: str | None = None
    if resolved.is_relative_to(root):
        rel_path = resolved.relative_to(root).as_posix()

    if is_served and rel_path:
        scheme = "quartz-preview" if is_previewable_path(resolved) else "quartz-download"
        uri = f"{scheme}:{quote(rel_path, safe='/')}"
    else:
        uri = resolved.as_uri()
    return name, uri, rel_path


def _write_osc7501(seq: str, stream: TextIO | None = None) -> bool:
    from quartz.herdr import TERMINAL_WRITE_LOCK

    target = stream if stream is not None else (sys.__stdout__ if sys.__stdout__ is not None else sys.stdout)
    try:
        if target is None or (stream is None and not target.isatty()):
            return False
        with TERMINAL_WRITE_LOCK:
            target.write(seq)
            target.flush()
    except Exception:
        return False
    return True


def emit_cell_artifacts(
    files: Sequence[Mapping[str, Any]],
    *,
    cwd: Path,
    plain_output: bool = False,
    stream: TextIO | None = None,
) -> None:
    """Emit OSC 7501 artifact notices and printable OSC 8 links for ``cell.files``."""
    if not files:
        return
    from quartz.tui import render

    served = os.environ.get("QUARTZ_OSC7501") == "1"
    palette = active_palette()

    for meta in files:
        raw_path = str(meta.get("path") or "").strip()
        if not raw_path:
            continue
        name, uri, rel_path = build_artifact_link(meta, cwd=cwd, served=served)
        mime_type = str(meta.get("mime_type") or "").strip() or None
        try:
            size = max(0, int(meta.get("size") or 0))
        except TypeError, ValueError:
            size = 0
        size_label = format_artifact_size(size)

        if served and rel_path:
            _write_osc7501(
                format_osc7501_artifact(rel_path, name=name, mime_type=mime_type, size=size),
                stream=stream,
            )

        if plain_output:
            display_path = rel_path or raw_path
            sys.stdout.write(f"Attached: {name} ({size_label}) - {display_path}\n")
            sys.stdout.flush()
            continue

        line = Text()
        line.append("  ▸ Attached: ", style="dim")
        line.append(name, style=Style(color=palette.accent.color, underline=True, link=uri))
        line.append(f" ({size_label})", style="dim")
        render._active_printer().block(line)
