"""Tests for first-run onboarding, `quartz setup`, sandbox config, and `--help`."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from quartz.acp.types import DoctorReport
from quartz.cli.app import _build_arg_parser
from quartz.cli.onboarding import (
    SandboxEnv,
    _build_setup_parser,
    build_nono_command,
    build_srt_settings,
    detect_sandbox_env,
    run_onboarding_wizard,
    write_acp_config,
    write_srt_settings,
)
from quartz.errors import CredentialError
from quartz.providers.registry import load_model_config
from quartz.providers.selection import build_provider


def test_auto_provider_missing_credentials_does_not_blame_deepseek(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUARTZ_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    with pytest.raises(CredentialError) as excinfo:
        build_provider(provider="auto")
    msg = str(excinfo.value)
    assert "quartz setup" in msg
    assert "deepseek" not in msg.lower()


def test_help_lists_all_subcommands() -> None:
    help_text = _build_arg_parser().format_help()
    for cmd in ("quartz setup", "quartz auth", "quartz mcp", "quartz channel", "quartz acp", "quartz sudo"):
        assert cmd in help_text


def test_setup_parser_flags() -> None:
    args = _build_setup_parser().parse_args(["--acp", "--cwd", "/tmp"])
    assert args.acp is True
    assert args.cwd == Path("/tmp")


def test_build_nono_command_includes_editable_root(tmp_path: Path) -> None:
    plain = build_nono_command(None)
    assert "--allow-cwd" in plain
    assert "-- quartz" in plain
    assert str(tmp_path) not in plain

    editable = build_nono_command(tmp_path)
    assert f"--read {tmp_path}" in editable


def test_build_and_write_srt_settings(tmp_path: Path) -> None:
    or_cfg = build_srt_settings("openrouter")
    assert or_cfg["network"]["allowedDomains"] == ["openrouter.ai"]
    assert "~/.ssh" in or_cfg["filesystem"]["denyRead"]

    custom_cfg = build_srt_settings("custom", custom_base_url="https://llm.internal:8443/v1")
    assert custom_cfg["network"]["allowedDomains"] == ["llm.internal"]

    fallback_cfg = build_srt_settings(None)
    assert "openrouter.ai" in fallback_cfg["network"]["allowedDomains"]
    assert "api.openai.com" in fallback_cfg["network"]["allowedDomains"]

    out = write_srt_settings(or_cfg, tmp_path / ".srt-settings.json")
    assert json.loads(out.read_text(encoding="utf-8")) == or_cfg


def test_write_acp_config_merges_and_drops_none(tmp_path: Path) -> None:
    cfg_path = tmp_path / "acp.json"
    cfg_path.write_text(json.dumps({"args": ["--sandbox"], "model": "old-model"}), encoding="utf-8")
    write_acp_config({"command": "agy", "mode": "auto", "model": None}, path=cfg_path)
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["args"] == ["--sandbox"]
    assert data["command"] == "agy"
    assert data["mode"] == "auto"
    assert "model" not in data


def test_detect_sandbox_env_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SRT_ACTIVE", "1")
    env = detect_sandbox_env()
    assert env.in_sandbox is True


async def test_onboarding_first_run_start_now(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_login(target: str | None = None, *, prompt_model: bool | None = None) -> str:
        assert prompt_model is True
        return "openrouter"

    async def _fake_pick(title: str, options: Any, current: str | None = None) -> str:
        return "start"

    monkeypatch.setattr("quartz.cli.onboarding._login_provider", _fake_login)
    monkeypatch.setattr("quartz.cli.onboarding._pick_option", _fake_pick)
    monkeypatch.setattr(
        "quartz.cli.onboarding.detect_sandbox_env",
        lambda: SandboxEnv(in_sandbox=False, has_nono=True, has_srt=True),
    )

    should_launch = await run_onboarding_wizard(cwd=tmp_path, allow_mode_choice=False)
    assert should_launch is True


async def test_onboarding_first_run_writes_srt_settings_and_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    picks = iter(["sandbox", "write"])

    async def _fake_login(target: str | None = None, *, prompt_model: bool | None = None) -> str:
        return "openai"

    async def _fake_pick(title: str, options: Any, current: str | None = None) -> str:
        return next(picks)

    monkeypatch.setattr("quartz.cli.onboarding._login_provider", _fake_login)
    monkeypatch.setattr("quartz.cli.onboarding._pick_option", _fake_pick)
    monkeypatch.setattr(
        "quartz.cli.onboarding.detect_sandbox_env",
        lambda: SandboxEnv(in_sandbox=False, has_srt=True),
    )

    srt_file = tmp_path / ".srt-settings.json"
    should_launch = await run_onboarding_wizard(cwd=tmp_path, allow_mode_choice=False, srt_path=srt_file)
    assert should_launch is False
    written = json.loads(srt_file.read_text(encoding="utf-8"))
    assert written["network"]["allowedDomains"] == ["api.openai.com"]


async def test_onboarding_first_run_skips_safety_prompt_when_already_sandboxed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fake_login(target: str | None = None, *, prompt_model: bool | None = None) -> str:
        return "openrouter"

    monkeypatch.setattr("quartz.cli.onboarding._login_provider", _fake_login)
    monkeypatch.setattr("quartz.cli.onboarding.detect_sandbox_env", lambda: SandboxEnv(in_sandbox=True))

    should_launch = await run_onboarding_wizard(cwd=tmp_path, allow_mode_choice=False)
    assert should_launch is True


async def test_onboarding_acp_mode_probes_and_writes_acp_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    picks = iter(["acp", "auto", "fake-model-1", "high"])

    async def _fake_pick(title: str, options: Any, current: str | None = None) -> str:
        return next(picks)

    async def _fake_prompt(label: str, **kwargs: Any) -> str:
        return "agy"

    class _FakeManager:
        def __init__(self, cwd: Path, cfg: Any) -> None:
            self.cfg = cfg

        async def doctor(self) -> DoctorReport:
            return DoctorReport(
                command="agy",
                found=True,
                agent_name="Agy",
                agent_version="1.0",
                models=("fake-model-1", "fake-model-2"),
                modes=("auto", "accept-edits", "plan"),
                thought_levels=("low", "high"),
            )

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr("quartz.cli.onboarding._pick_option", _fake_pick)
    monkeypatch.setattr("quartz.cli.onboarding._prompt_input", _fake_prompt)
    monkeypatch.setattr("quartz.cli.onboarding.AgyManager", _FakeManager)

    acp_path = tmp_path / "acp.json"
    should_launch = await run_onboarding_wizard(cwd=tmp_path, allow_mode_choice=True, acp_config_path=acp_path)
    assert should_launch is False
    saved = json.loads(acp_path.read_text(encoding="utf-8"))
    assert saved["enabled"] is True
    assert saved["command"] == "agy"
    assert saved["mode"] == "auto"
    assert saved["model"] == "fake-model-1"
    assert saved["thought_level"] == "high"
    assert saved["permission_policy"] == {"execute": True}


async def test_login_custom_provider_saves_picked_default_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.tui.provider_setup import _login_provider

    monkeypatch.setenv("QUARTZ_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))

    async def _fake_form(title: str, fields: Any) -> dict[str, str]:
        return {"base_url": "http://localhost:11434/v1", "api_key": "ollama"}

    async def _fake_pick_model(title: str, models: list[str], **kwargs: Any) -> tuple[str, str]:
        assert "qwen3-coder:30b" in models
        return ("qwen3-coder:30b", "medium")

    monkeypatch.setattr("quartz.tui.provider_setup._prompt_form", _fake_form)
    monkeypatch.setattr("quartz.tui.provider_setup.discover_models", lambda p: (["qwen3-coder:30b"], None))
    monkeypatch.setattr("quartz.tui.provider_setup._pick_model_and_effort", _fake_pick_model)

    provider = await _login_provider("custom")
    assert provider == "custom"
    saved = load_model_config()
    assert saved["provider"] == "custom"
    assert saved["model"] == "qwen3-coder:30b"
    assert saved["effort"] == "medium"


def test_setup_cli_requires_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.cli.onboarding import _handle_setup_cli

    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit) as excinfo:
        _handle_setup_cli([])
    assert excinfo.value.code == 1


async def test_full_setup_keeps_existing_auth_from_real_auth_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.core.providers_service import save_provider_auth

    monkeypatch.setenv("QUARTZ_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    save_provider_auth("openrouter", "sk-or-test-key")
    save_provider_auth("openai", "sk-openai-test-key")

    # When no default model is saved yet, full setup prompts to choose among
    # logged-in providers and picks a default model & effort.
    picks = iter(["full", "openai", "skip", "no", "no", "no"])
    picked_provider_for_model: list[str] = []

    async def _fake_pick(title: str, options: Any, **kwargs: Any) -> str:
        return next(picks)

    async def _fake_pick_model(provider: str, **kwargs: Any) -> tuple[str, str]:
        picked_provider_for_model.append(provider)
        return ("gpt-5", "medium")

    monkeypatch.setattr("quartz.cli.onboarding._pick_option", _fake_pick)
    monkeypatch.setattr("quartz.cli.onboarding._pick_and_save_default_model", _fake_pick_model)
    monkeypatch.setattr(
        "quartz.cli.onboarding.detect_sandbox_env",
        lambda: SandboxEnv(in_sandbox=False, has_nono=False, has_srt=False, has_docker=False, editable_root=None),
    )

    should_launch = await run_onboarding_wizard(cwd=tmp_path, allow_mode_choice=True)
    assert should_launch is False
    assert picked_provider_for_model == ["openai"]


async def test_login_provider_keep_existing_credentials_skips_api_key_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.core.providers_service import save_provider_auth
    from quartz.tui.provider_setup import _login_provider

    monkeypatch.setenv("QUARTZ_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    save_provider_auth("openrouter", "sk-or-test-key")

    async def _fake_pick(title: str, options: Any, **kwargs: Any) -> str:
        return "keep"

    async def _fail_prompt(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("Should not prompt for API key when keeping existing credentials")

    async def _fake_pick_model(title: str, models: list[str], **kwargs: Any) -> tuple[str, str]:
        return ("anthropic/claude-sonnet-4", "medium")

    monkeypatch.setattr("quartz.tui.provider_setup._pick_option", _fake_pick)
    monkeypatch.setattr("quartz.tui.provider_setup._prompt_input", _fail_prompt)
    monkeypatch.setattr("quartz.tui.provider_setup.discover_models", lambda p: (["anthropic/claude-sonnet-4"], None))
    monkeypatch.setattr("quartz.tui.provider_setup._pick_model_and_effort", _fake_pick_model)

    provider = await _login_provider("openrouter", prompt_model=True)
    assert provider == "openrouter"
    saved = load_model_config()
    assert saved["provider"] == "openrouter"
    assert saved["model"] == "anthropic/claude-sonnet-4"
