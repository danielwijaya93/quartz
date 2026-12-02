"""Tests for surfacing kernel quotas and security governance in /settings and /api/settings."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from quartz.core.commands.settings_cmds import cmd_settings
from quartz.kernel.sandbox import build_sandbox_env
from quartz.settings import Settings, load_settings, save_settings
from quartz.web.app import create_app


class _FakeRuntime:
    def __init__(self, cwd: Path | None = None) -> None:
        self.compact_reserve_tokens = 16_384
        self.keep_recent_tokens = 32_000
        self.progress_every = 5
        self.background_check_every = 300
        self.notifications = True
        self.kernel = SimpleNamespace(configure=lambda **_kw: None)
        self.cwd = cwd or Path(".")
        self.system_prompt = ""
        self.base_system_prompt = ""
        self.system_prompt_append = ""
        self.active_session = SimpleNamespace(id="sess-test", cwd=self.cwd)

    def close(self) -> None:
        return None


def _fake_runtime(cwd: Path | None = None) -> Any:
    return _FakeRuntime(cwd=cwd)


def test_settings_persists_new_governance_and_security_fields(tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    s = Settings(
        sandbox_env_passthrough=("MY_APP_ENV", "CUSTOM_FLAG"),
    )
    save_settings(s, path=cfg)
    loaded = load_settings(path=cfg)
    assert loaded.sandbox_env_passthrough == ("MY_APP_ENV", "CUSTOM_FLAG")


def test_sandbox_env_passthrough_honors_config_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.json"
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(cfg))
    save_settings(Settings(sandbox_env_passthrough=("CUSTOM_FLAG",)), path=cfg)

    env = build_sandbox_env({"PATH": "/usr/bin", "CUSTOM_FLAG": "yes", "OPENAI_API_KEY": "sk-no"})
    assert env.get("CUSTOM_FLAG") == "yes"
    assert "OPENAI_API_KEY" not in env


def test_tui_settings_command_updates_validates_and_blocks_host_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.json"
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(cfg))
    rt = _fake_runtime()

    # Empty /settings shows all new sections
    overview = cmd_settings(rt, "")
    assert overview is not None
    assert "sandbox_env_passthrough" in overview.body

    # Update passthrough settings
    r6 = cmd_settings(rt, "sandbox_env MY_VAR,OTHER_VAR")
    assert r6 is not None and r6.kind != "error"

    loaded = load_settings(path=cfg)
    assert loaded.sandbox_env_passthrough == ("MY_VAR", "OTHER_VAR")

    # Attempting to add host secret to sandbox_env_passthrough MUST fail validation
    r_bad = cmd_settings(rt, "sandbox_env QUARTZ_WEB_TOKEN,MY_VAR")
    assert r_bad is not None and r_bad.kind == "error"
    assert "QUARTZ_WEB_TOKEN" in (r_bad.message or r_bad.body)

    # Clear passthrough with "none"
    r_clr = cmd_settings(rt, "sandbox_env none")
    assert r_clr is not None and r_clr.kind != "error"
    loaded2 = load_settings(path=cfg)
    assert loaded2.sandbox_env_passthrough == ()


def test_web_api_settings_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.json"
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(cfg))

    def _dummy_build(_sid: str | None = None, _cwd: Path | None = None) -> tuple[Any, Any]:
        return _fake_runtime(cwd=tmp_path), _FakeRuntime(cwd=tmp_path)

    token = "tok-settings-gov"
    app = create_app(
        cwd=tmp_path,
        build=_dummy_build,
        auth_token=token,
    )

    with TestClient(app) as client:
        r_get = client.get("/api/settings", headers={"Authorization": f"Bearer {token}"})
        assert r_get.status_code == 200
        body = r_get.json()
        assert "reserve" in body["values"]
