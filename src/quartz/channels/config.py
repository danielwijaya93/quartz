"""Non-secret registry of configured Quartz channels (`~/.quartz/channels/config.json`)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from quartz._platform import write_private_file

__all__ = [
    "DEFAULT_CHANNEL_CONFIG_PATH",
    "get_channel_entry",
    "list_channel_entries",
    "load_channel_registry",
    "save_channel_entry",
]

DEFAULT_CHANNEL_CONFIG_PATH = Path.home() / ".quartz" / "channels" / "config.json"


def _empty_registry() -> dict[str, Any]:
    return {"version": 1, "default": None, "channels": {}}


def load_channel_registry(path: Path | None = None) -> dict[str, Any]:
    """Load the channel registry JSON, returning an empty structure if missing or invalid."""
    cfg_path = (path or DEFAULT_CHANNEL_CONFIG_PATH).expanduser()
    if not cfg_path.is_file():
        return _empty_registry()
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return _empty_registry()
    if not isinstance(raw, dict):
        return _empty_registry()
    channels = raw.get("channels")
    if not isinstance(channels, dict):
        channels = {}
    clean_channels = {str(k): dict(v) for k, v in channels.items() if isinstance(v, Mapping)}
    default = raw.get("default")
    default_str = str(default) if isinstance(default, str) and default in clean_channels else None
    return {
        "version": int(raw.get("version") or 1),
        "default": default_str,
        "channels": clean_channels,
    }


def save_channel_entry(
    name: str,
    entry: Mapping[str, Any],
    *,
    path: Path | None = None,
    set_default: bool = False,
) -> Path:
    """Upsert a non-secret channel entry into the registry file atomically."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Channel registry entry name must be non-empty")
    cfg_path = (path or DEFAULT_CHANNEL_CONFIG_PATH).expanduser()
    reg = load_channel_registry(cfg_path)
    merged = dict(reg["channels"].get(clean_name) or {})
    for key, value in entry.items():
        if value is None:
            continue
        merged[str(key)] = value
    reg["channels"][clean_name] = merged
    if (set_default or not reg.get("default")) and merged.get("kind") != "webmail":
        reg["default"] = clean_name
    payload = json.dumps(reg, indent=2, sort_keys=True) + "\n"
    return write_private_file(cfg_path, payload, mode=0o600)


def list_channel_entries(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Return a copy of all registered channel entries."""
    reg = load_channel_registry(path)
    return {k: dict(v) for k, v in reg["channels"].items()}


def get_channel_entry(
    name: str | None = None,
    *,
    path: Path | None = None,
    acp_direct: bool | None = None,
) -> dict[str, Any] | None:
    """Resolve a channel entry by explicit name, ``acp_direct`` hint, default, or first email entry."""
    reg = load_channel_registry(path)
    channels: dict[str, dict[str, Any]] = reg["channels"]
    if not channels:
        return None
    if name is not None:
        entry = channels.get(name)
        return dict(entry) if entry is not None else None
    if acp_direct is True:
        if "agy" in channels:
            return dict(channels["agy"])
        for entry in channels.values():
            if entry.get("acp_direct") is True or entry.get("kind") == "acp_direct":
                return dict(entry)
    if acp_direct is False:
        if "email" in channels:
            return dict(channels["email"])
        for entry in channels.values():
            if entry.get("kind") != "webmail" and not entry.get("acp_direct"):
                return dict(entry)
    default_name = reg.get("default")
    if isinstance(default_name, str) and default_name in channels:
        return dict(channels[default_name])
    for entry in channels.values():
        if entry.get("kind") != "webmail":
            return dict(entry)
    return None
