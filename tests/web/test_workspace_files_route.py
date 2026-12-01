"""Tests for session-scoped /api/workspace/files resolution."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from quartz.web.app import create_app


def test_workspace_files_resolves_explicit_session_id(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)
    monkeypatch.setenv("SESSION_DIR", str(tmp_path / "sessions"))

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    (ws_a / "alpha.py").write_text("x = 1\n", encoding="utf-8")
    (ws_b / "beta.py").write_text("y = 2\n", encoding="utf-8")

    import conftest

    def build(_session_id: str | None, cwd: Path | None = None, *, sandbox: bool | None = None) -> tuple[Any, bool]:
        del sandbox
        return conftest.make_runtime(cwd or ws_a), False

    app = create_app(build=build, cwd=ws_a)
    with TestClient(app) as client:
        sess_a = app.state.manager.create_session(ws_a)
        sess_b = app.state.manager.create_session(ws_b)
        assert app.state.manager.current_session is sess_b

        r_a = client.get("/api/workspace/files", params={"session_id": sess_a.runtime.active_session.id})
        assert r_a.status_code == 200
        assert "alpha.py" in r_a.json()["files"]
        assert "beta.py" not in r_a.json()["files"]

        r_b = client.get("/api/workspace/files", params={"session_id": sess_b.runtime.active_session.id})
        assert r_b.status_code == 200
        assert "beta.py" in r_b.json()["files"]
