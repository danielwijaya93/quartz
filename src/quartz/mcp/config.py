"""MCP server config and tool-cache files.

Pure filesystem work: read/write `mcp.json`, add/remove/enable servers, and
cache the discovered tool list. No protocol, no async -- everything here is
testable against a tmp dir. The JSON-RPC client lives in `quartz.mcp.client`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

type _StatSig = tuple[int, int, int] | None

_CACHE_LOCK = threading.Lock()
_TOOL_CACHE_MEM: dict[str, tuple[_StatSig, dict[str, list[dict[str, Any]]]]] = {}
_RAW_CONFIG_MEM: dict[str, tuple[_StatSig, dict[str, dict[str, Any]]]] = {}
_PENDING_INVALIDATIONS: dict[str, dict[str, int]] = {}
_INVALIDATION_GEN = 0


def _stat_sig(path: Path) -> _StatSig:
    """Return ``(st_ino, st_mtime_ns, st_size)`` or ``None`` if absent/unreadable."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _apply_pending_invalidations(
    path_key: str,
    data: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    pending = _PENDING_INVALIDATIONS.get(path_key)
    if not pending:
        return dict(data)
    return {k: v for k, v in data.items() if k not in pending}


def default_mcp_config_path() -> Path:
    """Return the active MCP config file path (MCP_CONFIG or ~/.quartz/mcp.json)."""
    env_cfg = os.getenv("MCP_CONFIG")
    if env_cfg:
        return Path(env_cfg).expanduser().resolve()
    return (Path.home() / ".quartz" / "mcp.json").resolve()


def default_mcp_cache_path() -> Path:
    """Return the local MCP tool-schema cache path (~/.quartz/mcp_cache.json)."""
    return Path.home() / ".quartz" / "mcp_cache.json"


def load_mcp_tool_cache(cache_path: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    """Load cached MCP tool names and parameter lists by server name.

    Cached in memory and invalidated when ``(st_ino, st_mtime_ns, st_size)`` changes
    or when an in-memory invalidation is pending disk flush.
    """
    path = cache_path or default_mcp_cache_path()
    path_key = str(path)
    sig = _stat_sig(path)
    with _CACHE_LOCK:
        cached = _TOOL_CACHE_MEM.get(path_key)
        if cached is not None and cached[0] == sig:
            return _apply_pending_invalidations(path_key, cached[1])
    if sig is None:
        with _CACHE_LOCK:
            _TOOL_CACHE_MEM.pop(path_key, None)
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        data: dict[str, list[dict[str, Any]]] = raw if isinstance(raw, dict) else {}
    except Exception:
        return {}
    with _CACHE_LOCK:
        _TOOL_CACHE_MEM[path_key] = (sig, data)
        return _apply_pending_invalidations(path_key, data)


def save_mcp_tool_cache(
    updates: dict[str, list[dict[str, Any]]],
    cache_path: Path | None = None,
) -> None:
    """Merge and persist MCP tool summaries into the local cache file."""
    from quartz._io import atomic_update_json

    path = cache_path or default_mcp_cache_path()
    path_key = str(path)
    try:
        atomic_update_json(path, lambda existing: existing.update(updates), mode=0o600)
        with _CACHE_LOCK:
            pending = _PENDING_INVALIDATIONS.get(path_key)
            if pending:
                for srv in updates:
                    pending.pop(srv, None)
                if not pending:
                    _PENDING_INVALIDATIONS.pop(path_key, None)
            _TOOL_CACHE_MEM.pop(path_key, None)
    except Exception:
        logger.debug("Failed to save MCP tool cache", exc_info=True)


def mark_mcp_tool_cache_dirty(server: str, cache_path: Path | None = None) -> int:
    """Immediately invalidate ``server`` in memory without touching the filesystem.

    Returns the invalidation generation token for this ``(path, server)`` pair so
    an off-loop disk flush does not clear a newer invalidation.
    """
    global _INVALIDATION_GEN
    path = cache_path or default_mcp_cache_path()
    path_key = str(path)
    with _CACHE_LOCK:
        _INVALIDATION_GEN += 1
        gen = _INVALIDATION_GEN
        pending = _PENDING_INVALIDATIONS.setdefault(path_key, {})
        pending[server] = gen
        cached = _TOOL_CACHE_MEM.get(path_key)
        if cached is not None and server in cached[1]:
            cached[1].pop(server, None)
        return gen


def invalidate_mcp_tool_cache(
    server: str,
    cache_path: Path | None = None,
    *,
    generation: int | None = None,
) -> None:
    """Remove cached tool entries for `server` so the next lookup refreshes from the server."""
    from quartz._io import atomic_update_json

    path = cache_path or default_mcp_cache_path()
    path_key = str(path)
    gen = mark_mcp_tool_cache_dirty(server, path) if generation is None else generation
    if not path.is_file():
        with _CACHE_LOCK:
            pending = _PENDING_INVALIDATIONS.get(path_key)
            if pending and pending.get(server) == gen:
                pending.pop(server, None)
                if not pending:
                    _PENDING_INVALIDATIONS.pop(path_key, None)
        return

    def _drop(existing: dict[str, Any]) -> bool:
        if server not in existing:
            return False
        del existing[server]
        return True

    try:
        atomic_update_json(path, _drop, mode=0o600, write_if=bool)
        with _CACHE_LOCK:
            pending = _PENDING_INVALIDATIONS.get(path_key)
            if pending and pending.get(server) == gen:
                pending.pop(server, None)
                if not pending:
                    _PENDING_INVALIDATIONS.pop(path_key, None)
            _TOOL_CACHE_MEM.pop(path_key, None)
    except Exception:
        logger.debug("Failed to invalidate MCP tool cache", exc_info=True)


_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand_env_vars(value: str, env: Mapping[str, str] | None = None) -> str:
    """Expand `${VAR}` placeholders from `env` (defaulting to `os.environ`)."""
    source = os.environ if env is None else env
    return _ENV_VAR_RE.sub(lambda m: source.get(m.group(1), m.group(0)), value)


def load_raw_mcp_config(config_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read all server entries from the MCP config file without filtering disabled ones.

    Cached in memory and invalidated when ``(st_ino, st_mtime_ns, st_size)`` changes.
    """
    path = config_path or default_mcp_config_path()
    path_key = str(path)
    sig = _stat_sig(path)
    with _CACHE_LOCK:
        cached = _RAW_CONFIG_MEM.get(path_key)
        if cached is not None and cached[0] == sig:
            return dict(cached[1])
    if sig is None:
        with _CACHE_LOCK:
            _RAW_CONFIG_MEM.pop(path_key, None)
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return {}
    mcp_servers = data.get("mcpServers")
    parsed = {str(k): v for k, v in mcp_servers.items() if isinstance(v, dict)} if isinstance(mcp_servers, dict) else {}
    with _CACHE_LOCK:
        _RAW_CONFIG_MEM[path_key] = (sig, parsed)
    return dict(parsed)


def add_mcp_server(name: str, spec: dict[str, Any], config_path: Path | None = None) -> Path:
    """Add or update an MCP server entry in ~/.quartz/mcp.json (or MCP_CONFIG)."""
    from quartz._io import atomic_update_json

    path = config_path or default_mcp_config_path()

    def _add(data: dict[str, Any]) -> None:
        mcp_servers = data.setdefault("mcpServers", {})
        if not isinstance(mcp_servers, dict):
            mcp_servers = {}
            data["mcpServers"] = mcp_servers
        mcp_servers[name] = spec

    atomic_update_json(path, _add, mode=0o600)
    with _CACHE_LOCK:
        _RAW_CONFIG_MEM.pop(str(path), None)
    invalidate_mcp_tool_cache(name)
    return path


def remove_mcp_server(name: str, config_path: Path | None = None) -> bool:
    """Remove an MCP server entry from ~/.quartz/mcp.json (or MCP_CONFIG)."""
    from quartz._io import atomic_update_json

    path = config_path or default_mcp_config_path()
    if not path.is_file():
        return False

    def _remove(data: dict[str, Any]) -> bool:
        mcp_servers = data.get("mcpServers")
        if not isinstance(mcp_servers, dict) or name not in mcp_servers:
            return False
        del mcp_servers[name]
        return True

    removed = atomic_update_json(path, _remove, mode=0o600, write_if=bool)
    if removed:
        with _CACHE_LOCK:
            _RAW_CONFIG_MEM.pop(str(path), None)
        invalidate_mcp_tool_cache(name)
    return removed


def set_mcp_server_enabled(name: str, enabled: bool, config_path: Path | None = None) -> bool:
    """Enable or disable an existing MCP server entry in ~/.quartz/mcp.json."""
    from quartz._io import atomic_update_json

    path = config_path or default_mcp_config_path()
    if not path.is_file():
        return False

    def _set_enabled(data: dict[str, Any]) -> bool:
        mcp_servers = data.get("mcpServers")
        if not isinstance(mcp_servers, dict) or name not in mcp_servers or not isinstance(mcp_servers[name], dict):
            return False
        if enabled:
            mcp_servers[name].pop("enabled", None)
        else:
            mcp_servers[name]["enabled"] = False
        return True

    updated = atomic_update_json(path, _set_enabled, mode=0o600, write_if=bool)
    if updated:
        with _CACHE_LOCK:
            _RAW_CONFIG_MEM.pop(str(path), None)
    return updated


def project_mcp_config_path(cwd: Path) -> Path:
    """Return the project-local MCP config path (`<cwd>/.quartz/mcp.json`)."""
    return (cwd / ".quartz" / "mcp.json").resolve()


def load_mcp_servers(cwd: Path | None = None) -> dict[str, dict[str, Any]]:
    """Discover enabled MCP servers: global config (or MCP_CONFIG) plus `<cwd>/.quartz/mcp.json`.

    Project `.quartz/mcp.json` entries override global entries of the same name
    (matching `.quartz/helpers.py`).
    """
    global_raw = load_raw_mcp_config()
    merged = dict(global_raw)
    if cwd is not None:
        project_path = project_mcp_config_path(cwd)
        if project_path != default_mcp_config_path() and project_path.is_file():
            merged.update(load_raw_mcp_config(project_path))
    return {name: spec for name, spec in merged.items() if spec.get("enabled", True) is not False}
