"""Thread-safe, atomic auth.json credential store."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

_AUTH_LOCK = threading.RLock()


def auth_lock() -> threading.RLock:
    """Return the reentrant lock guarding auth.json reads, writes, and token refreshes."""
    return _AUTH_LOCK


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
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(data, dict):
            return {}
        if _scrub_legacy_credentials(data):
            write_auth_json(data, cfg)
            _scrub_legacy_side_files(cfg)
        return data


def write_auth_json(data: dict[str, Any], path: Path | None = None) -> Path:
    """Atomically write auth.json with 0o600 permissions under the store lock."""
    with _AUTH_LOCK:
        cfg = path or auth_file_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=cfg.parent,
                prefix=".auth.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                with contextlib.suppress(OSError):
                    os.chmod(tmp_path, 0o600)
                tmp.write(json.dumps(data, indent=2) + "\n")
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, cfg)
        except BaseException:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
            raise
        return cfg


def update_auth_json[T](
    mutator: Callable[[dict[str, Any]], T],
    path: Path | None = None,
) -> T:
    """Atomically read, mutate, and write auth.json under the store lock."""
    with _AUTH_LOCK:
        cfg = path or auth_file_path()
        data = read_auth_json(cfg)
        result = mutator(data)
        write_auth_json(data, cfg)
        return result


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
    with _AUTH_LOCK:
        data = read_auth_json(path)
        cleaned_url = base_url.strip() if isinstance(base_url, str) and base_url.strip() else None
        creds = ApiKeyCredentials(api_key=api_key.strip(), base_url=cleaned_url)
        data[provider] = creds.to_dict()
        return write_auth_json(data, path)


def delete_provider_auth(provider: str, path: Path | None = None) -> bool:
    """Remove stored credentials for a provider from auth.json."""
    with _AUTH_LOCK:
        cfg = path or auth_file_path()
        if not cfg.is_file():
            return False
        data = read_auth_json(cfg)
        if provider not in data:
            return False
        del data[provider]
        write_auth_json(data, cfg)
        return True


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
