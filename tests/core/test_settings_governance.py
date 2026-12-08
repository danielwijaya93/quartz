"""Tests for surfacing session quotas in /settings."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from quartz.core.commands.settings_cmds import cmd_settings
from quartz.settings import load_settings, save_settings


class _FakeRuntime:
    def __init__(self, cwd: Path | None = None) -> None:
        self.compact_reserve_tokens = 16_384
        self.keep_recent_tokens = 32_000
        self.progress_every = 5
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


def test_tui_settings_command_updates_cadence_and_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.json"
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(cfg))
    rt = _fake_runtime()

    overview = cmd_settings(rt, "")
    assert overview is not None
    assert "progress_every" in overview.body

    r_progress = cmd_settings(rt, "progress 9")
    assert r_progress is not None and r_progress.kind != "error"
    loaded = load_settings(path=cfg)
    assert loaded.progress_every == 9

    r_bad = cmd_settings(rt, "progress -1")
    assert r_bad is not None and r_bad.kind == "error"

    r_notify = cmd_settings(rt, "notifications off")
    assert r_notify is not None and r_notify.kind != "error"
    assert load_settings(path=cfg).notifications is False

    r_tokens = cmd_settings(rt, "reserve 8189")
    assert r_tokens is not None and r_tokens.kind != "error"
    assert load_settings(path=cfg).compact_reserve_tokens == 8189

    save_settings(load_settings(path=cfg), path=cfg)
