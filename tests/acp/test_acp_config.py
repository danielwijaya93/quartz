"""Tests for the ACP bridge config loader and result types."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from quartz.acp.config import acp_config_from_dict, load_acp_config, load_raw_acp_config
from quartz.acp.types import AgyResult, PermissionDecision, ToolCallSummary


def _write_cfg(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "acp.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_missing_file_yields_defaults(tmp_path: Path) -> None:
    cfg = load_acp_config(tmp_path / "missing.json")
    assert cfg.enabled is True
    assert cfg.command == "agy"
    assert cfg.mode == "auto"
    assert cfg.permission_policy.execute is True
    assert cfg.permission_policy.edit is True
    assert cfg.cancel_grace_s == 3.0


def test_malformed_file_yields_defaults(tmp_path: Path) -> None:
    path = tmp_path / "acp.json"
    path.write_text("{ not json", encoding="utf-8")
    assert load_raw_acp_config(path) == {}
    assert load_acp_config(path).command == "agy"


def test_valid_overrides_apply(tmp_path: Path) -> None:
    path = _write_cfg(
        tmp_path,
        {
            "enabled": False,
            "command": "example-agent",
            "args": ["acp", "--sandbox"],
            "model": "example-model-x",
            "thought_level": "low",
            "mode": "plan",
            "timeout_s": 600,
            "permission_policy": {"execute": True, "edit": False},
        },
    )
    cfg = load_acp_config(path)
    assert cfg.enabled is False
    assert cfg.command == "example-agent"
    assert cfg.args == ("acp", "--sandbox")
    assert cfg.model == "example-model-x"
    assert cfg.thought_level == "low"
    assert cfg.mode == "plan"
    assert cfg.timeout_s == 600.0
    assert cfg.permission_policy.execute is True
    assert cfg.permission_policy.edit is False
    assert cfg.permission_policy.read is True


def test_invalid_field_types_fall_back(tmp_path: Path) -> None:
    path = _write_cfg(tmp_path, {"enabled": "yes", "timeout_s": "soon", "mode": 42, "args": "acp"})
    cfg = load_acp_config(path)
    assert cfg.enabled is True
    assert cfg.timeout_s == 1800.0
    assert cfg.mode == "auto"
    assert cfg.args == ()


def test_cancel_grace_clamped_below_gateway_shutdown_grace() -> None:
    cfg = acp_config_from_dict({"cancel_grace_s": 30})
    assert cfg.cancel_grace_s == 3.0


def test_env_expansion_in_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_AGENT_BIN", "example-agent")
    cfg = acp_config_from_dict({"command": "${EXAMPLE_AGENT_BIN}"})
    assert cfg.command == "example-agent"


def test_resolve_command_uses_which(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("quartz.acp.config.os.path.expandvars", lambda p: p)
    cfg = acp_config_from_dict({"command": "example-agent"})
    monkeypatch.setattr(
        "shutil.which", lambda name, path=None: "/usr/bin/example-agent" if name == "example-agent" else None
    )
    assert cfg.resolve_command() == "/usr/bin/example-agent"


def test_result_roundtrip_nested() -> None:
    result = AgyResult(
        text="done",
        tool_calls=(
            ToolCallSummary(tool_call_id="t1", title="Run tests", kind="execute", status="completed", summary="ok"),
        ),
        stop_reason="end_turn",
        session_id="s-1",
        warnings=("thought level downgraded",),
        context_used=10,
        context_size=100,
        elapsed_s=1.5,
    )
    restored = AgyResult.from_dict(result.to_dict())
    assert restored == result


def test_result_from_dict_tolerates_garbage() -> None:
    assert AgyResult.from_dict(None).text == ""
    assert AgyResult.from_dict({"tool_calls": "nope", "elapsed_s": "x"}).tool_calls == ()


def test_permission_decision_wire_shapes() -> None:
    assert PermissionDecision.selected("opt-1").to_wire() == {"outcome": {"outcome": "selected", "optionId": "opt-1"}}
    assert PermissionDecision.cancelled().to_wire() == {"outcome": {"outcome": "cancelled"}}


def test_config_is_frozen() -> None:
    cfg = acp_config_from_dict({})
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.enabled = False  # type: ignore[misc]
