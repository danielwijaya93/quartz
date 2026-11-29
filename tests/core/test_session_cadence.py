"""Tests for per-session progress_every and background_check_every overrides."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from quartz.bootstrap import BootstrapOptions, build_runtime
from quartz.core.session import Session
from quartz.settings import Settings, clear_settings_cache, save_settings
from quartz.web.schemas import parse_client_frame
from quartz.web.snapshot import build_session_snapshot


def test_session_cadence_persists_loads_forks_and_clears(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    cwd = tmp_path / "proj"
    cwd.mkdir()

    s = Session.create(cwd, sessions_dir=sessions_dir)
    s.set_progress_every(10)
    s.set_background_check_every(60)
    s.save_messages([{"role": "user", "content": "hi"}])

    loaded, _ = Session.load(s.id, sessions_dir=sessions_dir)
    assert loaded.progress_every == 10
    assert loaded.background_check_every == 60

    forked, _ = Session.fork(s.id, cwd, sessions_dir=sessions_dir)
    forked_loaded, _ = Session.load(forked.id, sessions_dir=sessions_dir)
    assert forked_loaded.progress_every == 10
    assert forked_loaded.background_check_every == 60

    loaded.set_progress_every(None)
    loaded.set_background_check_every(None)
    reloaded, _ = Session.load(s.id, sessions_dir=sessions_dir)
    assert reloaded.progress_every is None
    assert reloaded.background_check_every is None


def test_session_cadence_rejects_invalid_values(tmp_path: Path) -> None:
    s = Session.create(tmp_path, sessions_dir=tmp_path / "sessions")
    with pytest.raises(ValueError):
        s.set_progress_every(-1)
    with pytest.raises(ValueError):
        s.set_progress_every(True)
    with pytest.raises(ValueError):
        s.set_background_check_every(90_000)


def test_bootstrap_resolves_session_cadence_with_global_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr("quartz.providers.registry.config_file_path", lambda: cfg_path)
    monkeypatch.setattr("quartz.core.session.default_sessions_dir", lambda: tmp_path / "sessions")
    clear_settings_cache()
    save_settings(Settings(progress_every=7, background_check_every=120), path=cfg_path)

    cwd = tmp_path / "work"
    cwd.mkdir()
    sessions_dir = tmp_path / "sessions"
    sess = Session.create(cwd, sessions_dir=sessions_dir)
    sess.set_progress_every(2)
    sess.save_messages([{"role": "user", "content": "hello"}])

    class _FakeKernel:
        def __init__(self, **_kw: Any) -> None:
            self.configured: list[dict[str, Any]] = []

        def start(self) -> None:
            pass

        def close(self) -> None:
            pass

        def configure(self, **kw: Any) -> None:
            self.configured.append(kw)

        def running_bash_count(self) -> int:
            return 0

    fake_client = SimpleNamespace(list_models=list, list_model_details=list)
    rt, _ = build_runtime(
        BootstrapOptions(
            cwd=cwd,
            resume_id=sess.id,
            kernel_factory=lambda cwd: _FakeKernel(),
            client_factory=lambda: (fake_client, "openai", "gpt-5", "medium", 128_000),
            trust_project=True,
        )
    )
    assert rt.progress_every == 2
    assert rt.background_check_every == 120

    snap = build_session_snapshot(
        rt,
        turn_running=False,
        streaming_text="",
        messages=[],
        commands=[],
        pending_permission=None,
    )
    assert snap["progressEvery"] == 2
    assert snap["progressEveryOverride"] == 2
    assert snap["globalProgressEvery"] == 7
    assert snap["backgroundCheckEvery"] == 120
    assert snap["backgroundCheckEveryOverride"] is None
    assert snap["globalBackgroundCheckEvery"] == 120
    clear_settings_cache()


def test_ws_cadence_frames_parse() -> None:
    f1 = parse_client_frame({"type": "set_progress_every", "value": 3})
    assert f1.type == "set_progress_every" and f1.value == 3
    f2 = parse_client_frame({"type": "set_progress_every", "value": None})
    assert f2.type == "set_progress_every" and f2.value is None
    f3 = parse_client_frame({"type": "set_background_check_every", "value": 60})
    assert f3.type == "set_background_check_every" and f3.value == 60
