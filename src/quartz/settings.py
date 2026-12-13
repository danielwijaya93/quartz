"""JSON-backed user-preference settings for Quartz (stored in `~/.quartz/config.json`)."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
import re
import stat
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_COMPACT_RESERVE_TOKENS = 16_384
DEFAULT_KEEP_RECENT_TOKENS = 32_000
DEFAULT_PROGRESS_EVERY = 0
DEFAULT_NOTIFICATIONS_ENABLED = True
DEFAULT_THEME = "quartz-ansi"
DEFAULT_AGENTS_PROFILE = "default"
DEFAULT_EFFICIENT_MODE = False

_MIN_TOKENS = 256
_MAX_TOKENS = 10_000_000
_MAX_PROGRESS_EVERY = 1_000
_MAX_INLINE_WAIT_S = 3_600
DEFAULT_HEADLESS_INLINE_WAIT_S = 120
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_PERSISTED_FIELDS = (
    "compact_reserve_tokens",
    "keep_recent_tokens",
    "progress_every",
    "headless_inline_wait_s",
    "notifications",
    "theme",
    "agents_profile",
    "efficient_mode",
)


@dataclasses.dataclass(frozen=True)
class Settings:
    """User-tunable compaction, security, and resource quota preferences."""

    compact_reserve_tokens: int = DEFAULT_COMPACT_RESERVE_TOKENS
    keep_recent_tokens: int = DEFAULT_KEEP_RECENT_TOKENS
    progress_every: int = DEFAULT_PROGRESS_EVERY
    headless_inline_wait_s: int | None = DEFAULT_HEADLESS_INLINE_WAIT_S
    notifications: bool = DEFAULT_NOTIFICATIONS_ENABLED
    theme: str = DEFAULT_THEME
    agents_profile: str = DEFAULT_AGENTS_PROFILE
    efficient_mode: bool = DEFAULT_EFFICIENT_MODE


def config_file_path() -> Path:
    """Where the JSON config lives, honouring `QUARTZ_CONFIG_FILE`."""
    override = os.getenv("QUARTZ_CONFIG_FILE")
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".quartz" / "config.json").resolve()


def _config_path(path: Path | None = None) -> Path:
    return path if path is not None else config_file_path()


_SETTINGS_CACHE_LOCK = threading.Lock()
_SETTINGS_CACHE: dict[Path, tuple[tuple[int, int, int] | None, Settings]] = {}


def _stat_fingerprint(cfg: Path) -> tuple[int, int, int] | None:
    try:
        st = cfg.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def clear_settings_cache(path: Path | None = None) -> None:
    """Clear cached Settings for a specific config path or all paths."""
    with _SETTINGS_CACHE_LOCK:
        if path is None:
            _SETTINGS_CACHE.clear()
        else:
            _SETTINGS_CACHE.pop(path.expanduser().resolve(), None)


#: Settings keys that belonged to features Quartz no longer has. A config file
#: written by an older version keeps them forever unless something removes them.
_REMOVED_SETTINGS_KEYS: frozenset[str] = frozenset(
    {
        "auto_rename_enabled",
        "background_check_every",
        "bridge_timeout_s",
        "bridge_worker_timeout_s",
        "bot_max_consecutive_errors",
        "bot_max_usd_per_day",
        "bot_webhook_rate_limit",
        "kernel_max_mem_mb",
        "kernel_max_open_files",
        "kernel_max_processes",
        "model_pricing",
        "strict_snapshots",
        "track_chat_usage",
        "trusted_projects",
        "unpriced_fallback_input_per_m",
        "unpriced_fallback_output_per_m",
        "notify_approval",
        "notify_background",
        "notify_error",
        "notify_turn",
        "rich_ui",
        "sandbox",
        "sandbox_env_passthrough",
        "stt_model",
        "watcher_antistall_default",
        "watcher_antistall_max_nudges",
        "watcher_default_max_turns",
        "watcher_default_prompt",
        "watcher_delay_seconds",
        "watcher_model",
        "watcher_provider",
        "web_idle_hours",
        "web_max_live_sessions",
    }
)


def _prune_removed_keys(cfg: Path, raw: dict[str, Any]) -> dict[str, Any]:
    """Drop settings for removed features and rewrite the file once when they exist."""
    if not _REMOVED_SETTINGS_KEYS.intersection(raw):
        return raw
    with contextlib.suppress(OSError):
        update_config_json(
            lambda data: {k: v for k, v in data.items() if k not in _REMOVED_SETTINGS_KEYS},
            path=cfg,
        )
    return {k: v for k, v in raw.items() if k not in _REMOVED_SETTINGS_KEYS}


def _read_raw_checked(cfg: Path) -> tuple[dict[str, Any], bool]:
    if not cfg.is_file():
        return {}, True
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, False
    return (data, True) if isinstance(data, dict) else ({}, False)


def _read_raw(path: Path | None) -> dict[str, Any]:
    data, _ = _read_raw_checked(_config_path(path))
    return data


def _coerce_optional_int_range(value: Any, default: int | None, lo: int, hi: int) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, str) and value.strip():
        try:
            value = int(value.strip())
        except ValueError:
            return default
    return value if isinstance(value, int) and lo <= value <= hi else default


def _coerce_int_range(value: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, str) and value.strip():
        try:
            value = int(value.strip())
        except ValueError:
            return default
    return value if isinstance(value, int) and lo <= value <= hi else default


def _coerce_text(value: Any, default: str) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()[:64]
    return default


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"1", "true", "yes", "on"}:
            return True
        if norm in {"0", "false", "no", "off"}:
            return False
    return default


def load_settings(path: Path | None = None) -> Settings:
    """Load settings from config.json with a stat-validated in-memory cache (never raises)."""
    cfg = _config_path(path).expanduser().resolve()
    fp = _stat_fingerprint(cfg)
    with _SETTINGS_CACHE_LOCK:
        cached = _SETTINGS_CACHE.get(cfg)
        if cached is not None and cached[0] == fp:
            return cached[1]

    raw, cacheable = _read_raw_checked(cfg)
    if cacheable:
        pruned = _prune_removed_keys(cfg, raw)
        if pruned is not raw:
            raw = pruned
            fp = _stat_fingerprint(cfg)
    loaded = Settings(
        compact_reserve_tokens=_coerce_int_range(raw.get("compact_reserve_tokens"), DEFAULT_COMPACT_RESERVE_TOKENS, _MIN_TOKENS, _MAX_TOKENS),
        keep_recent_tokens=_coerce_int_range(raw.get("keep_recent_tokens"), DEFAULT_KEEP_RECENT_TOKENS, _MIN_TOKENS, _MAX_TOKENS),
        progress_every=_coerce_int_range(raw.get("progress_every"), DEFAULT_PROGRESS_EVERY, 0, _MAX_PROGRESS_EVERY),
        headless_inline_wait_s=_coerce_optional_int_range(raw.get("headless_inline_wait_s"), DEFAULT_HEADLESS_INLINE_WAIT_S, 0, _MAX_INLINE_WAIT_S),
        notifications=_coerce_bool(raw.get("notifications"), DEFAULT_NOTIFICATIONS_ENABLED),
        theme=_coerce_text(raw.get("theme"), DEFAULT_THEME),
        agents_profile=_coerce_text(raw.get("agents_profile"), DEFAULT_AGENTS_PROFILE),
        efficient_mode=_coerce_bool(raw.get("efficient_mode"), DEFAULT_EFFICIENT_MODE),
    )
    if cacheable:
        # Only cache if the file did not change mid-read.
        after_fp = _stat_fingerprint(cfg)
        if after_fp == fp:
            with _SETTINGS_CACHE_LOCK:
                _SETTINGS_CACHE[cfg] = (after_fp, loaded)
    return loaded


def _valid_int_range(value: int, lo: int, hi: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi


def validate_tokens(value: int) -> bool:
    return _valid_int_range(value, _MIN_TOKENS, _MAX_TOKENS)


def validate_progress_every(value: int) -> bool:
    return _valid_int_range(value, 0, _MAX_PROGRESS_EVERY)


def update_config_json(
    mutator: Callable[[dict[str, Any]], dict[str, Any] | None],
    path: Path | None = None,
) -> Path:
    """Atomically read-modify-write config.json under an advisory file lock."""
    import hashlib

    cfg = _config_path(path)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    lock_key = hashlib.blake2b(str(cfg.expanduser().resolve()).encode("utf-8"), digest_size=8).hexdigest()
    lock_path = Path(tempfile.gettempdir()) / f"quartz-config-{lock_key}.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        try:
            import fcntl

            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        except (ImportError, OSError):
            pass
        try:
            data, valid = _read_raw_checked(cfg)
            if not valid:
                raise ValueError(f"Refusing to overwrite unreadable or invalid config file: {cfg}")
            result = mutator(data)
            updated = result if isinstance(result, dict) else data
            existing_mode = stat.S_IMODE(cfg.stat().st_mode) if cfg.exists() else None
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=cfg.parent, prefix=f".{cfg.name}.", suffix=".tmp", delete=False
                ) as tmp:
                    tmp_path = Path(tmp.name)
                    if existing_mode is not None:
                        os.chmod(tmp_path, existing_mode)
                    tmp.write(json.dumps(updated, indent=2) + "\n")
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.replace(tmp_path, cfg)
            except BaseException:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
                raise
        finally:
            try:
                import fcntl

                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except (ImportError, OSError):
                pass
    clear_settings_cache(cfg)
    return cfg


def settings_as_dict(settings: Settings) -> dict[str, Any]:
    """Return the JSON-serialisable preference mapping for ``/settings list``."""
    out: dict[str, Any] = {}
    for k in _PERSISTED_FIELDS:
        val = getattr(settings, k)
        out[k] = list(val) if isinstance(val, tuple) else val
    return out


def save_settings(settings: Settings, path: Path | None = None) -> Path:
    """Persist settings, merging into the existing config (preserves provider/model/effort)."""
    serialized = settings_as_dict(settings)

    def _apply(data: dict[str, Any]) -> None:
        data.update(serialized)

    return update_config_json(_apply, path=path)
