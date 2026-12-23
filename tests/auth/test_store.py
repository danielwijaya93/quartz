"""Tests for quartz.auth.store thread-safe atomic auth.json credential storage."""

from __future__ import annotations

import json
import os
import stat
import threading
from pathlib import Path

import pytest

from quartz.auth.store import (
    ApiKeyCredentials,
    auth_file_path,
    delete_provider_auth,
    list_logged_in_providers,
    load_provider_auth,
    read_auth_json,
    save_provider_auth,
    update_auth_json,
    write_auth_json,
)


def test_auth_file_path_uses_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = tmp_path / "custom-auth.json"
    monkeypatch.setenv("QUARTZ_AUTH_FILE", str(custom))
    assert auth_file_path() == custom.resolve()

    monkeypatch.delenv("QUARTZ_AUTH_FILE", raising=False)
    assert auth_file_path() == (Path.home() / ".quartz" / "auth.json").resolve()


def test_write_and_read_auth_json_permissions_and_recovery(tmp_path: Path) -> None:
    cfg = tmp_path / "nested" / "auth.json"
    assert read_auth_json(cfg) == {}

    written = write_auth_json({"openai": {"api_key": "sk-test"}}, cfg)
    assert written == cfg
    assert cfg.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
    assert read_auth_json(cfg) == {"openai": {"api_key": "sk-test"}}

    # Corrupt JSON or non-dict JSON recovers cleanly to empty dict
    cfg.write_text("{not valid json", encoding="utf-8")
    assert read_auth_json(cfg) == {}

    cfg.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
    assert read_auth_json(cfg) == {}


def test_read_auth_json_scrubs_legacy_google_and_side_files(tmp_path: Path) -> None:
    cfg = tmp_path / "auth.json"
    side_file = tmp_path / "antigravity-version.json"
    side_file.write_text('{"version": "1"}', encoding="utf-8")
    cfg.write_text(
        json.dumps(
            {
                "google": {"access_token": "old-token"},
                "openai": {"api_key": "sk-keep"},
            }
        ),
        encoding="utf-8",
    )

    data = read_auth_json(cfg)
    assert data == {"openai": {"api_key": "sk-keep"}}
    assert not side_file.exists()
    persisted = json.loads(cfg.read_text(encoding="utf-8"))
    assert "google" not in persisted
    assert persisted["openai"]["api_key"] == "sk-keep"


def test_api_key_credentials_round_trip_and_validation() -> None:
    creds = ApiKeyCredentials(api_key="sk-123", base_url="https://api.example.com/v1")
    assert creds.to_dict() == {"api_key": "sk-123", "base_url": "https://api.example.com/v1"}
    assert ApiKeyCredentials.from_dict({"api_key": "  sk-123  ", "base_url": " https://x.test "}) == ApiKeyCredentials(
        api_key="sk-123", base_url="https://x.test"
    )

    no_url = ApiKeyCredentials(api_key="sk-only")
    assert no_url.to_dict() == {"api_key": "sk-only"}
    assert ApiKeyCredentials.from_dict({"api_key": "sk-only", "base_url": "   "}) == no_url

    assert ApiKeyCredentials.from_dict({}) is None
    assert ApiKeyCredentials.from_dict({"api_key": "   "}) is None
    assert ApiKeyCredentials.from_dict({"api_key": 123}) is None


def test_provider_auth_crud_and_listing(tmp_path: Path) -> None:
    cfg = tmp_path / "auth.json"
    assert load_provider_auth("openai", cfg) is None
    assert delete_provider_auth("openai", cfg) is False
    assert list_logged_in_providers(cfg) == {}

    save_provider_auth("openai", "  sk-openai  ", path=cfg)
    save_provider_auth("custom", "sk-custom", base_url=" https://llm.local/v1 ", path=cfg)

    loaded_openai = load_provider_auth("openai", cfg)
    assert loaded_openai == ApiKeyCredentials(api_key="sk-openai", base_url=None)
    loaded_custom = load_provider_auth("custom", cfg)
    assert loaded_custom == ApiKeyCredentials(api_key="sk-custom", base_url="https://llm.local/v1")
    assert list_logged_in_providers(cfg) == {"openai": "api_key", "custom": "api_key"}

    assert delete_provider_auth("missing", cfg) is False
    assert delete_provider_auth("openai", cfg) is True
    assert load_provider_auth("openai", cfg) is None
    assert list_logged_in_providers(cfg) == {"custom": "api_key"}


def test_update_auth_json_is_thread_safe(tmp_path: Path) -> None:
    cfg = tmp_path / "auth.json"
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            barrier.wait()
            update_auth_json(lambda d: d.__setitem__(f"p{idx}", {"api_key": f"sk-{idx}"}), cfg)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    listed = list_logged_in_providers(cfg)
    assert listed == {f"p{i}": "api_key" for i in range(8)}


def test_atomic_update_json_refuses_to_wipe_corrupt_file(tmp_path: Path) -> None:
    from quartz._io import atomic_update_json

    cfg = tmp_path / "creds.json"
    cfg.write_text("{corrupt", encoding="utf-8")

    with pytest.raises(json.JSONDecodeError):
        atomic_update_json(cfg, lambda d: d.__setitem__("openai", {"api_key": "sk-new"}))

    assert cfg.read_text(encoding="utf-8") == "{corrupt"

    cfg.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
    with pytest.raises(ValueError, match="Expected JSON object"):
        atomic_update_json(cfg, lambda d: d.__setitem__("openai", {"api_key": "sk-new"}))
