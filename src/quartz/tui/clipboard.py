"""Best-effort OS clipboard image reading for desktop terminal paste (Ctrl+V / Alt+V)."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from quartz.media import MediaAttachment, _maybe_optimize_image, validate_image_bytes

_PREFERRED_IMAGE_MIMES = ("image/png", "image/jpeg", "image/webp")
_CLIPBOARD_TIMEOUT_S = 2.0


def _read_wayland_clipboard_image() -> tuple[bytes, str] | None:
    if not os.environ.get("WAYLAND_DISPLAY") or not shutil.which("wl-paste"):
        return None
    try:
        listed = subprocess.run(
            ["wl-paste", "--list-types"],
            capture_output=True,
            text=True,
            timeout=_CLIPBOARD_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode != 0:
        return None
    types = {line.strip().lower() for line in listed.stdout.splitlines() if line.strip()}
    chosen = next((m for m in _PREFERRED_IMAGE_MIMES if m in types), None)
    if chosen is None:
        return None
    try:
        res = subprocess.run(
            ["wl-paste", "--no-newline", "--type", chosen],
            capture_output=True,
            timeout=_CLIPBOARD_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or not res.stdout:
        return None
    return res.stdout, chosen


def _read_x11_clipboard_image() -> tuple[bytes, str] | None:
    if not os.environ.get("DISPLAY") or not shutil.which("xclip"):
        return None
    try:
        listed = subprocess.run(
            ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"],
            capture_output=True,
            text=True,
            timeout=_CLIPBOARD_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode != 0:
        return None
    types = {line.strip().lower() for line in listed.stdout.splitlines() if line.strip()}
    chosen = next((m for m in _PREFERRED_IMAGE_MIMES if m in types), None)
    if chosen is None:
        return None
    try:
        res = subprocess.run(
            ["xclip", "-selection", "clipboard", "-t", chosen, "-o"],
            capture_output=True,
            timeout=_CLIPBOARD_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or not res.stdout:
        return None
    return res.stdout, chosen


def _read_macos_clipboard_image() -> tuple[bytes, str] | None:
    if sys.platform != "darwin" or not shutil.which("osascript"):
        return None
    with tempfile.TemporaryDirectory(prefix="quartz-clip-") as td:
        out_path = Path(td) / "clip.png"
        script = (
            'try\n'
            '  set imgData to the clipboard as «class PNGf»\n'
            f'  set f to open for access POSIX file "{out_path}" with write permission\n'
            '  write imgData to f\n'
            '  close access f\n'
            'on error\n'
            '  return "NO_IMAGE"\n'
            'end try'
        )
        try:
            res = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=_CLIPBOARD_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if res.returncode != 0 or "NO_IMAGE" in res.stdout or not out_path.is_file():
            return None
        raw = out_path.read_bytes()
        return (raw, "image/png") if raw else None


def read_clipboard_image() -> MediaAttachment | None:
    """Return a ``MediaAttachment`` if the OS clipboard currently holds an image, else ``None``."""
    found = (
        _read_wayland_clipboard_image()
        or _read_x11_clipboard_image()
        or _read_macos_clipboard_image()
    )
    if found is None:
        return None
    raw, mime = found
    try:
        validate_image_bytes(raw, mime, label="clipboard")
    except ValueError:
        return None
    raw, mime = _maybe_optimize_image(raw, mime)
    ext = mime.split("/", 1)[1].replace("jpeg", "jpg")
    return MediaAttachment(
        mime_type=mime,
        data_b64=base64.b64encode(raw).decode("ascii"),
        label=f"clipboard.{ext}",
        modality="image",
    )
