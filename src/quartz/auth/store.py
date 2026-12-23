"""Thread-safe, atomic auth.json credential store."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

_AUTH_LOCK = threading.RLock()


def auth_file_path() -> Path:
    """Return the resolved path to Quartz's auth.json file."""
    override = os.getenv("QUARTZ_AUTH_FILE")
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".quartz" / "auth.json").resolve()


LEGACY_PROVIDER_KEYS = ("google",)


def _scrub_legacy_credentials(data: dict[str, Any]) -> bool:
    """Drop credentials left by removed providers; True when anything was dropped."""
    scrubbed = False
    for key in LEGACY_PROVIDER_KEYS:
        if key in data:
            del data[key]
            scrubbed = True
    return scrubbed


def _scrub_legacy_side_files(cfg: Path) -> None:
    """Delete orphan cache files written for removed providers next to auth.json."""
    for name in ("antigravity-version.json",):
        side_file = cfg.parent / name
        if side_file.is_file():
            with contextlib.suppress(OSError):
                side_file.unlink()


def read_auth_json(path: Path | None = None) -> dict[str, Any]:
    """Read and parse auth.json under the store lock."""
    with _AUTH_LOCK:
        cfg = path or auth_file_path()
        if not cfg.is_file():
            return {}
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            return {}
        if not isinstance(data, dict):
            return {}
        if _scrub_legacy_credentials(data):
            with contextlib.suppress(OSError):
                write_auth_json(data, cfg)
            _scrub_legacy_side_files(cfg)
        return data


def write_auth_json(data: dict[str, Any], path: Path | None = None) -> Path:
    """Atomically write auth.json with 0o600 permissions under the store lock."""
    from quartz._io import atomic_write_json

    with _AUTH_LOCK:
        cfg = path or auth_file_path()
        return atomic_write_json(cfg, data, mode=0o600)


def update_auth_json[T](
    mutator: Callable[[dict[str, Any]], T],
    path: Path | None = None,
) -> T:
    """Atomically read, mutate, and write auth.json under the store lock."""
    from quartz._io import atomic_update_json

    with _AUTH_LOCK:
        cfg = path or auth_file_path()
        return atomic_update_json(cfg, mutator, mode=0o600)


@dataclasses.dataclass
class ApiKeyCredentials:
    """Stored API-key credentials for an OpenAI-compatible provider."""

    api_key: str
    base_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "api_key": self.api_key,
        }
        if self.base_url:
            out["base_url"] = self.base_url
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ApiKeyCredentials | None:
        api_key = data.get("api_key")
        if not isinstance(api_key, str) or not api_key.strip():
            return None
        base_url = data.get("base_url")
        cleaned_url = base_url.strip() if isinstance(base_url, str) and base_url.strip() else None
        return cls(api_key=api_key.strip(), base_url=cleaned_url)


def load_provider_auth(provider: str, path: Path | None = None) -> ApiKeyCredentials | None:
    """Load stored API-key credentials for a provider from auth.json."""
    with _AUTH_LOCK:
        data = read_auth_json(path)
        entry = data.get(provider)
        if not isinstance(entry, dict):
            return None
        return ApiKeyCredentials.from_dict(entry)


def save_provider_auth(
    provider: str,
    api_key: str,
    base_url: str | None = None,
    path: Path | None = None,
) -> Path:
    """Save API-key credentials for a provider in auth.json with 0o600 permissions."""
    cleaned_url = base_url.strip() if isinstance(base_url, str) and base_url.strip() else None
    creds = ApiKeyCredentials(api_key=api_key.strip(), base_url=cleaned_url)
    cfg = path or auth_file_path()
    update_auth_json(lambda data: data.__setitem__(provider, creds.to_dict()), cfg)
    return cfg


def delete_provider_auth(provider: str, path: Path | None = None) -> bool:
    """Remove stored credentials for a provider from auth.json."""
    from quartz._io import atomic_update_json

    with _AUTH_LOCK:
        cfg = path or auth_file_path()
        if not cfg.is_file():
            return False

        def _delete(data: dict[str, Any]) -> bool:
            if provider not in data:
                return False
            del data[provider]
            return True

        return atomic_update_json(cfg, _delete, mode=0o600, write_if=bool)


def list_logged_in_providers(path: Path | None = None) -> dict[str, str]:
    """Return {provider_name: auth_type} for all providers stored in auth.json."""
    with _AUTH_LOCK:
        result: dict[str, str] = {}
        data = read_auth_json(path)
        for name, entry in data.items():
            if not isinstance(entry, dict):
                continue
            if ApiKeyCredentials.from_dict(entry) is not None:
                result[name] = "api_key"
        return result
