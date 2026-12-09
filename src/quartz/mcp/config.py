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
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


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
    """Load cached MCP tool names and parameter lists by server name."""
    path = cache_path or default_mcp_cache_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_mcp_tool_cache(
    updates: dict[str, list[dict[str, Any]]],
    cache_path: Path | None = None,
) -> None:
    """Merge and persist MCP tool summaries into the local cache file."""
    path = cache_path or default_mcp_cache_path()
    existing = load_mcp_tool_cache(path)
    existing.update(updates)
    try:
        _write_mcp_json(path, existing)
    except Exception:
        logger.debug("Failed to save MCP tool cache", exc_info=True)


def invalidate_mcp_tool_cache(server: str, cache_path: Path | None = None) -> None:
    """Remove cached tool entries for `server` so the next lookup refreshes from the server."""
    path = cache_path or default_mcp_cache_path()
    existing = load_mcp_tool_cache(path)
    if server not in existing:
        return
    del existing[server]
    try:
        _write_mcp_json(path, existing)
    except Exception:
        logger.debug("Failed to invalidate MCP tool cache", exc_info=True)


_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand_env_vars(value: str, env: Mapping[str, str] | None = None) -> str:
    """Expand `${VAR}` placeholders from `env` (defaulting to `os.environ`)."""
    source = os.environ if env is None else env
    return _ENV_VAR_RE.sub(lambda m: source.get(m.group(1), m.group(0)), value)


def load_raw_mcp_config(config_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read all server entries from the MCP config file without filtering disabled ones."""
    path = config_path or default_mcp_config_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    mcp_servers = data.get("mcpServers")
    if not isinstance(mcp_servers, dict):
        return {}
    return {str(k): v for k, v in mcp_servers.items() if isinstance(v, dict)}


def _write_mcp_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write MCP config JSON with 0o600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            os.chmod(tmp_path, 0o600)
            tmp.write(json.dumps(data, indent=2) + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def add_mcp_server(
    name: str, spec: dict[str, Any], config_path: Path | None = None
) -> Path:
    """Add or update an MCP server entry in ~/.quartz/mcp.json (or MCP_CONFIG)."""
    path = config_path or default_mcp_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}
    mcp_servers = data.setdefault("mcpServers", {})
    if not isinstance(mcp_servers, dict):
        mcp_servers = {}
        data["mcpServers"] = mcp_servers
    mcp_servers[name] = spec
    _write_mcp_json(path, data)
    return path


def remove_mcp_server(name: str, config_path: Path | None = None) -> bool:
    """Remove an MCP server entry from ~/.quartz/mcp.json (or MCP_CONFIG)."""
    path = config_path or default_mcp_config_path()
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    mcp_servers = data.get("mcpServers")
    if not isinstance(mcp_servers, dict) or name not in mcp_servers:
        return False
    del mcp_servers[name]
    _write_mcp_json(path, data)
    return True


def set_mcp_server_enabled(
    name: str, enabled: bool, config_path: Path | None = None
) -> bool:
    """Enable or disable an existing MCP server entry in ~/.quartz/mcp.json."""
    path = config_path or default_mcp_config_path()
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    mcp_servers = data.get("mcpServers")
    if not isinstance(mcp_servers, dict) or name not in mcp_servers or not isinstance(mcp_servers[name], dict):
        return False
    if enabled:
        mcp_servers[name].pop("enabled", None)
    else:
        mcp_servers[name]["enabled"] = False
    _write_mcp_json(path, data)
    return True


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

