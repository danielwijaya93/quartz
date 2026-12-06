"""Tests for GET/PUT /api/settings/agents-md global AGENTS.md editing."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from quartz.web.app import create_app


class _FakeRuntime:
    def __init__(self, cwd: Path, system_prompt: str = "base prompt") -> None:
        self.cwd = cwd
        self.system_prompt = system_prompt
        self.active_session = SimpleNamespace(id="sess-1", messages=[])
        self.kernel = SimpleNamespace(close=lambda: None)
        self.messages: list[Any] = []
        self.watcher_service: Any = None


def _make_fake_runtime(cwd: Path, system_prompt: str = "base prompt") -> Any:
    return _FakeRuntime(cwd=cwd, system_prompt=system_prompt)


def _make_app(tmp_path: Path, *, built_runtime: Any | None = None, auth_token: str | None = None) -> Any:
    def _build(_sid: str | None, _cwd: Path | None = None, **_kwargs: Any) -> tuple[Any, bool]:
        rt = built_runtime if built_runtime is not None else _make_fake_runtime(tmp_path)
        return rt, False

    return create_app(build=_build, cwd=tmp_path, dev=True, auth_token=auth_token)


def test_get_global_agents_md_missing_and_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents_file = tmp_path / "home" / ".quartz" / "AGENTS.md"
    monkeypatch.setenv("QUARTZ_AGENTS_FILE", str(agents_file))

    app = _make_app(tmp_path)
    with TestClient(app) as client:
        resp = client.get("/api/settings/agents-md")
        assert resp.status_code == 200
        data = resp.json()
        assert data == {"content": "", "path": str(agents_file.resolve()), "exists": False}

        agents_file.parent.mkdir(parents=True, exist_ok=True)
        agents_file.write_text("# Global Rules\nBe concise.\n", encoding="utf-8")

        resp2 = client.get("/api/settings/agents-md")
        assert resp2.status_code == 200
        assert resp2.json() == {
            "content": "# Global Rules\nBe concise.\n",
            "path": str(agents_file.resolve()),
            "exists": True,
        }


def test_put_global_agents_md_writes_and_refreshes_live_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents_file = tmp_path / "nested" / ".quartz" / "AGENTS.md"
    monkeypatch.setenv("QUARTZ_AGENTS_FILE", str(agents_file))

    rt = _make_fake_runtime(tmp_path)
    app = _make_app(tmp_path, built_runtime=rt)
    with TestClient(app) as client:
        ws = app.state.manager.current_session
        ws.ensure_runtime()
        ws.set_system_prompt_append("OPENUI_APPEND_MARKER")

        resp = client.put(
            "/api/settings/agents-md",
            json={"content": "Always answer in haiku."},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["exists"] is True
        assert body["content"] == "Always answer in haiku."
        assert body["refreshedSessions"] == 1
        assert agents_file.read_text(encoding="utf-8") == "Always answer in haiku."
        assert "Always answer in haiku." in rt.system_prompt
        assert "OPENUI_APPEND_MARKER" in rt.system_prompt


def test_put_global_agents_md_validation_and_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents_file = tmp_path / ".quartz" / "AGENTS.md"
    monkeypatch.setenv("QUARTZ_AGENTS_FILE", str(agents_file))

    app = _make_app(tmp_path)
    with TestClient(app) as client:
        r_bad_type = client.put("/api/settings/agents-md", json={"content": 123})
        assert r_bad_type.status_code == 400

        r_missing = client.put("/api/settings/agents-md", json={})
        assert r_missing.status_code == 400

        r_big = client.put("/api/settings/agents-md", json={"content": "x" * (128 * 1024 + 1)})
        assert r_big.status_code == 413
        assert not agents_file.exists()


def test_global_agents_md_requires_auth_when_token_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents_file = tmp_path / ".quartz" / "AGENTS.md"
    monkeypatch.setenv("QUARTZ_AGENTS_FILE", str(agents_file))

    app = _make_app(tmp_path, auth_token="secret-token")
    with TestClient(app) as client:
        assert client.get("/api/settings/agents-md").status_code == 401
        assert client.put("/api/settings/agents-md", json={"content": "hi"}).status_code == 401

        headers = {"Authorization": "Bearer secret-token"}
        assert client.get("/api/settings/agents-md", headers=headers).status_code == 200
