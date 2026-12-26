"""Cross-platform helpers shared across Quartz subsystems (Python 3.13+ stdlib only)."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

__all__ = [
    "MACOS_TAILSCALE_APP_BIN",
    "find_tailscale_bin",
    "write_private_file",
]

MACOS_TAILSCALE_APP_BIN = Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")


def find_tailscale_bin() -> str | None:
    """Locate the ``tailscale`` CLI binary, including the macOS app bundle fallback."""
    found = shutil.which("tailscale")
    if found:
        return found
    if sys.platform == "darwin" and MACOS_TAILSCALE_APP_BIN.is_file():
        return str(MACOS_TAILSCALE_APP_BIN)
    return None


def write_private_file(
    path: Path,
    content: str,
    *,
    mode: int = 0o600,
    uid: int | None = None,
    gid: int | None = None,
) -> Path:
    """Atomically write *content* to *path* with permissions (and optional owner) set before publish."""
    target = path.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        if (uid is not None or gid is not None) and hasattr(os, "fchown"):
            os.fchown(fd, uid if uid is not None else -1, gid if gid is not None else -1)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target
