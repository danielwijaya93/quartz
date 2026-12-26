"""ACP bridge config-file loading (`~/.quartz/acp.json`).

Pure filesystem work, mirroring `quartz.mcp.config`: tolerant reads
(missing or malformed file yields defaults), `${VAR}` expansion, and
per-field coercion so one bad key never disables the bridge silently
in a confusing way -- invalid values fall back to the field default.

No credentials live here. The agent owns authentication; Quartz only
points at the binary and pins session defaults.
"""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Any

from quartz.acp.types import AcpConfig, PermissionPolicy

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

_POLICY_FIELDS = ("read", "search", "think", "fetch", "edit", "execute")


def default_acp_config_path() -> Path:
    """Return the active ACP config path (`ACP_CONFIG` or `~/.quartz/acp.json`)."""
    env_cfg = os.getenv("ACP_CONFIG")
    if env_cfg:
        return Path(env_cfg).expanduser().resolve()
    return (Path.home() / ".quartz" / "acp.json").resolve()


def expand_env_vars(value: str, env: dict[str, str] | None = None) -> str:
    """Expand `${VAR}` placeholders from `env` (defaulting to `os.environ`)."""
    source = os.environ if env is None else env
    return _ENV_VAR_RE.sub(lambda m: source.get(m.group(1), m.group(0)), value)


def load_raw_acp_config(config_path: Path | None = None) -> dict[str, Any]:
    """Read the raw ACP config dict; `{}` when missing or malformed."""
    path = config_path or default_acp_config_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _coerce_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _coerce_text(value: Any, default: str | None) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return default


def _coerce_timeout(value: Any, default: float, *, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    number = float(value)
    if not math.isfinite(number):
        return default
    return min(max(number, minimum), maximum)


def _coerce_policy(raw: Any) -> PermissionPolicy:
    defaults = PermissionPolicy()
    if not isinstance(raw, dict):
        return defaults
    values = {
        name: _coerce_bool(raw.get(name), bool(getattr(defaults, name))) for name in _POLICY_FIELDS
    }
    return PermissionPolicy(**values)


def acp_config_from_dict(raw: dict[str, Any]) -> AcpConfig:
    """Coerce a raw config dict into an `AcpConfig`, field by field."""
    defaults = AcpConfig()
    args_raw = raw.get("args")
    args = (
        tuple(expand_env_vars(str(a)) for a in args_raw if isinstance(a, str))
        if isinstance(args_raw, list)
        else defaults.args
    )
    command = _coerce_text(raw.get("command"), defaults.command) or defaults.command
    return AcpConfig(
        enabled=_coerce_bool(raw.get("enabled"), defaults.enabled),
        command=expand_env_vars(command),
        args=args,
        agent=_coerce_text(raw.get("agent"), defaults.agent),
        model=_coerce_text(raw.get("model"), defaults.model),
        thought_level=_coerce_text(raw.get("thought_level"), defaults.thought_level),
        mode=_coerce_text(raw.get("mode"), defaults.mode) or defaults.mode,
        timeout_s=_coerce_timeout(raw.get("timeout_s"), defaults.timeout_s, minimum=5.0, maximum=86400.0),
        # Cancel grace must stay well under the gateway shutdown grace.
        cancel_grace_s=_coerce_timeout(raw.get("cancel_grace_s"), defaults.cancel_grace_s, minimum=0.1, maximum=3.0),
        idle_process_timeout_s=_coerce_timeout(
            raw.get("idle_process_timeout_s"), defaults.idle_process_timeout_s, minimum=0.0, maximum=86400.0
        ),
        permission_policy=_coerce_policy(raw.get("permission_policy")),
    )


def load_acp_config(config_path: Path | None = None) -> AcpConfig:
    """Load the ACP bridge config, defaulting every missing/invalid field."""
    return acp_config_from_dict(load_raw_acp_config(config_path))
