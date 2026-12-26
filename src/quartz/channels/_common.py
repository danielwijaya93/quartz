"""Shared helpers and constants for Quartz channel CLI, setup, doctor, and provisioner."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from quartz._platform import MACOS_TAILSCALE_APP_BIN, find_tailscale_bin, write_private_file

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

_JMAP_ROUTE_RE = re.compile(r"(?:^|\s)/jmap(?:/|\s|$)")
_WELL_KNOWN_JMAP_ROUTE_RE = re.compile(r"(?:^|\s)/\.well-known/jmap(?:/|\s|$)")
_URL_TOKEN_RE = re.compile(r"https?://\S+")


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
