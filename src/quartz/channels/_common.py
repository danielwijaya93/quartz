"""Shared helpers and constants for Quartz channel CLI, setup, doctor, and provisioner."""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

__all__ = [
    "DEFAULT_LAUNCHD_PLIST_PATH",
    "DEFAULT_SYSTEMD_UNIT_PATH",
    "LAUNCHD_LABEL",
    "LAUNCHD_PLIST_NAME",
    "MACOS_TAILSCALE_APP_BIN",
    "SYSTEMD_UNIT_NAME",
    "find_tailscale_bin",
    "parse_tailscale_serve_port_443",
    "reject_newlines",
    "sanitize_url",
    "write_private_file",
]

SYSTEMD_UNIT_NAME = "quartz-channel-email.service"
DEFAULT_SYSTEMD_UNIT_PATH = Path.home() / ".config" / "systemd" / "user" / SYSTEMD_UNIT_NAME
LAUNCHD_LABEL = "com.quartz.channel.email"
LAUNCHD_PLIST_NAME = f"{LAUNCHD_LABEL}.plist"
DEFAULT_LAUNCHD_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / LAUNCHD_PLIST_NAME
MACOS_TAILSCALE_APP_BIN = Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")

_JMAP_ROUTE_RE = re.compile(r"(?:^|\s)/jmap(?:/|\s|$)")
_WELL_KNOWN_JMAP_ROUTE_RE = re.compile(r"(?:^|\s)/\.well-known/jmap(?:/|\s|$)")
_URL_TOKEN_RE = re.compile(r"https?://\S+")


def write_private_file(path: Path, content: str, *, mode: int = 0o600) -> Path:
    """Atomically write *content* to *path* with permissions *mode* set before writing."""
    target = path.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def reject_newlines(name: str, value: str) -> str:
    """Raise ``ValueError`` when *value* contains CR or LF characters."""
    if "\n" in value or "\r" in value:
        raise ValueError(f"{name} must not contain newline characters")
    return value


def sanitize_url(url: str | None) -> str | None:
    """Strip userinfo, query, and fragment from a URL for safe display/logging."""
    if not url:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    if not parsed.scheme or not parsed.netloc:
        return cleaned
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def find_tailscale_bin() -> str | None:
    """Locate the ``tailscale`` CLI binary, including the macOS app bundle fallback."""
    found = shutil.which("tailscale")
    if found:
        return found
    if sys.platform == "darwin" and MACOS_TAILSCALE_APP_BIN.is_file():
        return str(MACOS_TAILSCALE_APP_BIN)
    return None


def parse_tailscale_serve_port_443(stdout: str) -> tuple[bool, bool, bool]:
    """Parse ``tailscale serve status`` output for HTTPS port 443 and JMAP path routes.

    Returns ``(port_443_in_use, has_jmap, has_well_known_jmap)``.
    """
    text = (stdout or "").strip()
    if not text or "no serve config" in text.lower():
        return False, False, False

    port_443_in_use = False
    in_port_443_block = False
    has_jmap = False
    has_well_known = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        url_match = _URL_TOKEN_RE.search(line)
        is_route_line = line.startswith(("|--", "`--", "+--", "/"))
        if url_match and not is_route_line:
            parsed = urlsplit(url_match.group(0).rstrip(",)"))
            if parsed.scheme.lower() == "https" and parsed.port in (None, 443):
                port_443_in_use = True
                in_port_443_block = True
            else:
                in_port_443_block = False
            continue
        if in_port_443_block:
            if _JMAP_ROUTE_RE.search(line):
                has_jmap = True
            if _WELL_KNOWN_JMAP_ROUTE_RE.search(line):
                has_well_known = True

    return port_443_in_use, has_jmap, has_well_known
