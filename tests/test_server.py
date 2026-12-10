"""Tests for `quartz serve` PTY terminal, workspaces, file workflows, and notifications."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from quartz.server.app import create_app
from quartz.server.auth import ServerAuth, load_or_create_token
from quartz.server.events import EventBroker
from quartz.server.files import (
    browse_directories,
    list_workspace_files,
    resolve_workspace_path,
    save_uploaded_file,
)
from quartz.server.terminal import TerminalManager

# 1x1 transparent PNG
_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


def test_auth_token_generation_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QUARTZ_SERVER_TOKEN", raising=False)
    cfg = tmp_path / "server.json"
    tok1 = load_or_create_token(cfg)
    tok2 = load_or_create_token(cfg)
    assert tok1 == tok2
    assert len(tok1) >= 20

    auth = ServerAuth(tok1)
    assert auth.authorize(authorization=f"Bearer {tok1}")
    assert auth.authorize(cookie_token=tok1)
    assert auth.authorize(query_token=tok1)
    assert not auth.authorize(authorization="Bearer wrong")
    assert not auth.authorize()


def test_files_upload_listing_browse_and_traversal_guard(tmp_path: Path) -> None:
    (tmp_path / "alpha").mkdir()
    (tmp_path / "beta").mkdir()
    (tmp_path / ".hidden").mkdir()

    saved_img = save_uploaded_file(tmp_path, "screen shot.png", _PNG_BYTES)
    assert saved_img.is_image
    assert not saved_img.is_html
    assert saved_img.rel_path.startswith(".quartz/uploads/")
    assert saved_img.abs_path.is_file()

    with pytest.raises(ValueError, match="outside workspace"):
        resolve_workspace_path(tmp_path, "../etc/passwd")

    (tmp_path / "dashboard.html").write_text("<html><body>OK</body></html>", encoding="utf-8")
    listing = list_workspace_files(tmp_path, "term-1")
    names = [e["name"] for e in listing["entries"]]
    assert "dashboard.html" in names

    browsed = browse_directories(str(tmp_path))
    assert [d["name"] for d in browsed["dirs"]] == ["alpha", "beta"]


def test_server_auth_workspaces_terminals_and_file_endpoints(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "subproject").mkdir()
    (workspace / "report.html").write_text("<h1>Hello Report</h1>", encoding="utf-8")
    (workspace / "revised.xlsx").write_bytes(b"PK\x03\x04fake-xlsx")

    broker = EventBroker()
    cmd = ["python3", "-c", "import sys; sys.stdin.read()"]
    terminals = TerminalManager(default_cwd=workspace, broker=broker, command=cmd)
    auth = ServerAuth("secret-token")
    app = create_app(terminals=terminals, broker=broker, auth=auth, sessions_dir=tmp_path / "sessions")

    with TestClient(app) as client:
        assert client.get("/api/health").json()["ok"] is True
        assert client.get("/api/info").status_code == 401
        assert client.post("/api/auth/login", json={"token": "bad"}).status_code == 401
        assert client.post("/api/auth/login", json={"token": "secret-token"}).status_code == 200
        assert client.get("/api/info").status_code == 200

        # Recent workspaces & folder browser
        recent = client.get("/api/workspaces/recent").json()["workspaces"]
        assert any(w["path"] == str(workspace) for w in recent)
        browsed = client.get("/api/workspaces/browse", params={"path": str(workspace)}).json()
        assert [d["name"] for d in browsed["dirs"]] == ["subproject"]

        # Create terminal
        created = client.post("/api/terminals", json={"cwd": str(workspace), "cols": 80, "rows": 24})
        assert created.status_code == 201
        tid = created.json()["term_id"]

        # Upload screenshot + spreadsheet (with @mention injection)
        up_res = client.post(
            f"/api/terminals/{tid}/upload?inject=1",
            files=[
                ("files", ("shot.png", _PNG_BYTES, "image/png")),
                ("files", ("budget.xlsx", b"PK\x03\x04xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
            ],
        )
        assert up_res.status_code == 201
        assert len(up_res.json()["files"]) == 2

        # Preview HTML inline
        prev_res = client.get(f"/api/terminals/{tid}/preview/report.html")
        assert prev_res.status_code == 200
        assert "text/html" in prev_res.headers["content-type"]
        assert "inline" in prev_res.headers.get("content-disposition", "")
        assert "Hello Report" in prev_res.text

        # Download revised.xlsx as attachment
        dl_res = client.get(f"/api/terminals/{tid}/files/download", params={"path": "revised.xlsx"})
        assert dl_res.status_code == 200
        assert "attachment" in dl_res.headers.get("content-disposition", "")
        assert dl_res.content == b"PK\x03\x04fake-xlsx"

        # Traversal blocked
        assert client.get(f"/api/terminals/{tid}/files/download", params={"path": "../secret"}).status_code == 400

        # Kill terminal
        assert client.delete(f"/api/terminals/{tid}").json()["killed"] is True


@pytest.mark.asyncio
async def test_terminal_manager_pty_io_and_osc7501_notification(tmp_path: Path) -> None:
    broker = EventBroker()
    cmd = [
        "python3",
        "-c",
        (
            "import sys; "
            "sys.stdout.write('\\x1b]7501;state=done;title=Ready;msg=Finished\\x07'); "
            "sys.stdout.flush(); "
            "line = sys.stdin.readline(); "
            "sys.stdout.write('ECHO:' + line); "
            "sys.stdout.flush()"
        ),
    ]
    tm = TerminalManager(default_cwd=tmp_path, broker=broker, command=cmd)
    notif_events: list[str] = []

    async def _watch_notif() -> None:
        async for chunk in broker.subscribe_notifications(ping_interval_s=5.0):
            notif_events.append(chunk)
            if "event: turn_done" in chunk:
                break

    notif_task = asyncio.create_task(_watch_notif())
    await asyncio.sleep(0.02)

    term = tm.create(cwd=str(tmp_path), cols=80, rows=24)
    tm.resize(term.term_id, 100, 30)
    tm.write_input(term.term_id, "hello\n")

    await asyncio.wait_for(notif_task, timeout=3.0)
    for _ in range(30):
        if b"ECHO:hello" in term.replay_bytes():
            break
        await asyncio.sleep(0.05)

    assert b"ECHO:hello" in term.replay_bytes()
    assert any("event: turn_done" in c for c in notif_events)
    await tm.close_all()


def test_serve_bind_host_defaults_and_tailscale(monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.server import cli

    monkeypatch.setattr(cli, "_detect_tailscale_ip", lambda: "100.64.0.1")
    assert cli._resolve_bind_host(None, tailscale=False) == ("127.0.0.1", "100.64.0.1")
    assert cli._resolve_bind_host(None, tailscale=True) == ("100.64.0.1", "100.64.0.1")
    assert cli._resolve_bind_host("0.0.0.0", tailscale=False) == ("0.0.0.0", "100.64.0.1")

    with pytest.raises(ValueError, match="Cannot combine"):
        cli._resolve_bind_host("0.0.0.0", tailscale=True)

    monkeypatch.setattr(cli, "_detect_tailscale_ip", lambda: None)
    with pytest.raises(ValueError, match="Tailscale IPv4"):
        cli._resolve_bind_host(None, tailscale=True)


def test_serve_pairing_uri() -> None:
    from urllib.parse import parse_qs, urlparse

    from quartz.server import cli

    uri = cli._build_pairing_uri("http://100.64.0.1:8765/", "tok123", name="mac-mini")
    parsed = urlparse(uri)
    assert parsed.scheme == "quartz"
    assert parsed.netloc == "pair"
    qs = parse_qs(parsed.query)
    assert qs["url"] == ["http://100.64.0.1:8765"]
    assert qs["token"] == ["tok123"]
    assert qs["name"] == ["mac-mini"]
