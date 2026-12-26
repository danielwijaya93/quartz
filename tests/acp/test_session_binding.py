"""Session ACP-binding persistence: round-trip, clearing, and fork stripping."""

from __future__ import annotations

from pathlib import Path

from quartz.core.session import Session


def _make_session(tmp_path: Path) -> Session:
    return Session.create(tmp_path, sessions_dir=tmp_path / "sessions")


def test_binding_roundtrip_through_jsonl(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    session = Session.create(tmp_path, sessions_dir=sessions_dir)
    session.set_acp_binding(
        session_id="acp-session-123",
        cwd=str(tmp_path),
        model="example-model",
        thought_level="low",
        mode="plan",
    )
    session._ensure_meta_written()
    session.save_messages([{"role": "user", "content": "hi"}], compacted=False)

    loaded, _messages = Session.load(session.id, sessions_dir=sessions_dir)
    assert loaded.acp_session_id == "acp-session-123"
    assert loaded.acp_cwd == str(tmp_path)
    assert loaded.acp_model == "example-model"
    assert loaded.acp_thought_level == "low"
    assert loaded.acp_mode == "plan"


def test_binding_defaults_are_none(tmp_path: Path) -> None:
    session = _make_session(tmp_path)
    assert session.acp_session_id is None
    assert session.acp_model is None


def test_binding_clearing_model(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    session = Session.create(tmp_path, sessions_dir=sessions_dir)
    session.set_acp_binding(session_id="s-1", cwd=str(tmp_path), model="m1", thought_level="high", mode="auto")
    session._ensure_meta_written()
    session.set_acp_binding(session_id="s-2", cwd=str(tmp_path), model=None, thought_level=None, mode="auto")
    session.save_messages([{"role": "user", "content": "hi"}], compacted=False)

    loaded, _messages = Session.load(session.id, sessions_dir=sessions_dir)
    assert loaded.acp_session_id == "s-2"
    assert loaded.acp_model is None
    assert loaded.acp_thought_level is None
    assert loaded.acp_mode == "auto"


def test_fork_strips_acp_binding(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    session = Session.create(tmp_path, sessions_dir=sessions_dir)
    session.set_acp_binding(session_id="s-1", cwd=str(tmp_path), model="m1", mode="plan")
    session.save_messages([{"role": "user", "content": "hi"}], compacted=False)

    forked, _messages = Session.fork(session.id, tmp_path, sessions_dir=sessions_dir)
    assert forked.acp_session_id is None
    assert forked.acp_model is None
