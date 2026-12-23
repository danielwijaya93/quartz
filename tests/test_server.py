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
                (
                    "files",
                    (
                        "budget.xlsx",
                        b"PK\x03\x04xlsx",
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    ),
                ),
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
        if b"ECHO:hello" in term.replay_bytes()[0]:
            break
        await asyncio.sleep(0.05)

    assert b"ECHO:hello" in term.replay_bytes()[0]
    assert any("event: turn_done" in c for c in notif_events)
    await tm.close_all()


@pytest.mark.asyncio
async def test_terminal_replay_delta_and_full_modes(tmp_path: Path) -> None:
    import json

    from quartz.server.terminal import LiveTerminal

    t = LiveTerminal(term_id="term-test", cwd=tmp_path, pid=1, master_fd=-1)
    s1 = t.append_output(b"chunk-1\n")
    s2 = t.append_output(b"chunk-2\n")
    s3 = t.append_output(b"chunk-3\n")
    assert (s1, s2, s3) == (1, 2, 3)

    # Initial connect (no after_seq) -> full replay
    data, mode = t.replay_bytes()
    assert mode == "full"
    assert data == b"chunk-1\nchunk-2\nchunk-3\n"

    # Reconnect after seq 1 -> delta with only chunks 2 & 3
    delta, mode = t.replay_bytes(after_seq=1)
    assert mode == "delta"
    assert delta == b"chunk-2\nchunk-3\n"

    # Reconnect when already caught up -> empty delta
    empty, mode = t.replay_bytes(after_seq=3)
    assert mode == "delta"
    assert empty == b""

    # Verify subscribe() emits id:<seq> and replay_mode
    tm = TerminalManager(default_cwd=tmp_path, broker=EventBroker())
    tm._terminals[t.term_id] = t
    gen = tm.subscribe(t.term_id, after_seq=2, ping_interval_s=1.0)
    first_frame = await anext(gen)
    await gen.aclose()
    assert "id: 3\n" in first_frame
    payload_line = next(line for line in first_frame.splitlines() if line.startswith("data: "))
    payload = json.loads(payload_line[6:])
    assert payload["replay_mode"] == "delta"
    assert payload["seq"] == 3
    assert base64.b64decode(payload["replay_b64"]) == b"chunk-3\n"

    # Full replay slices cleanly from the last full-screen rebuild marker
    t.append_output(b"\x1b[3J\x1b[2J\x1b[Hrebuilt-transcript\n")
    full_after_clear, mode = t.replay_bytes()
    assert mode == "full"
    assert full_after_clear == b"\x1b[3J\x1b[2J\x1b[Hrebuilt-transcript\n"


@pytest.mark.asyncio
async def test_terminal_kill_sends_graceful_exit_before_sigterm(tmp_path: Path) -> None:
    marker = tmp_path / "graceful.txt"
    cmd = [
        "python3",
        "-c",
        (
            f"import pathlib, sys; "
            f"line = sys.stdin.readline(); "
            f"pathlib.Path({str(marker)!r}).write_text(line, encoding='utf-8')"
        ),
    ]
    tm = TerminalManager(default_cwd=tmp_path, broker=EventBroker(), command=cmd)
    term = tm.create(cwd=str(tmp_path), cols=80, rows=24)
    assert tm.kill(term.term_id, grace_s=2.0) is True
    assert tm.get(term.term_id) is None

    for _ in range(30):
        if marker.is_file() and not term.alive:
            break
        await asyncio.sleep(0.05)

    assert marker.is_file()
    assert "/exit" in marker.read_text(encoding="utf-8")
    assert not term.alive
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


def test_detect_tailscale_ip_prefers_unix_socket(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import socket as stdlib_socket
    import subprocess
    from types import SimpleNamespace

    from quartz.server import cli

    sock_path = tmp_path / "tailscaled.socket"
    srv = stdlib_socket.socket(stdlib_socket.AF_UNIX, stdlib_socket.SOCK_STREAM)
    try:
        srv.bind(str(sock_path))
        monkeypatch.setattr(cli.shutil, "which", lambda _name: "/opt/homebrew/bin/tailscale")
        monkeypatch.setattr(cli, "_TAILSCALE_SOCKET_CANDIDATES", (sock_path,))

        seen_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
            seen_cmds.append(cmd)
            if f"--socket={sock_path}" in cmd:
                return SimpleNamespace(returncode=0, stdout="100.88.215.30\n")
            raise subprocess.TimeoutExpired(cmd, 2.0)

        monkeypatch.setattr(cli.subprocess, "run", fake_run)

        assert cli._detect_tailscale_ip() == "100.88.215.30"
        assert seen_cmds == [["tailscale", f"--socket={sock_path}", "ip", "-4"]]
    finally:
        srv.close()


def test_detect_tailscale_ip_falls_back_to_default_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import socket as stdlib_socket
    from types import SimpleNamespace

    from quartz.server import cli

    sock_path = tmp_path / "stale.socket"
    srv = stdlib_socket.socket(stdlib_socket.AF_UNIX, stdlib_socket.SOCK_STREAM)
    try:
        srv.bind(str(sock_path))
        monkeypatch.setattr(cli.shutil, "which", lambda _name: "/usr/bin/tailscale")
        monkeypatch.setattr(cli, "_TAILSCALE_SOCKET_CANDIDATES", (sock_path,))

        seen_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
            seen_cmds.append(cmd)
            if f"--socket={sock_path}" in cmd:
                return SimpleNamespace(returncode=1, stdout="")
            return SimpleNamespace(returncode=0, stdout="warning: ignore me\n100.64.1.2\n")

        monkeypatch.setattr(cli.subprocess, "run", fake_run)

        assert cli._detect_tailscale_ip() == "100.64.1.2"
        assert seen_cmds == [
            ["tailscale", f"--socket={sock_path}", "ip", "-4"],
            ["tailscale", "ip", "-4"],
        ]
    finally:
        srv.close()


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


def test_terminal_session_meta_osc_and_stable_order(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from quartz.core.session_naming import format_osc7501_session, resolve_session_title
    from quartz.server.terminal import LiveTerminal

    tm = TerminalManager(default_cwd=tmp_path, broker=EventBroker())
    t1 = LiveTerminal(term_id="term-1", cwd=tmp_path, pid=1, master_fd=-1, created_at=100.0, last_activity=100.0)
    t2 = LiveTerminal(term_id="term-2", cwd=tmp_path, pid=2, master_fd=-1, created_at=200.0, last_activity=500.0)
    tm._terminals = {"term-2": t2, "term-1": t1}

    # Creation order is preserved even though term-2 has more recent activity.
    listed = tm.list_terminals()
    assert [item["term_id"] for item in listed] == ["term-1", "term-2"]

    # OSC 7501 session metadata updates session_id and title, and empty title clears it.
    seq = format_osc7501_session("sess-abc", title="Fix mobile close animation").encode("utf-8")
    tm._inspect_osc7501(t1, seq)
    assert t1.session_id == "sess-abc"
    assert t1.title == "Fix mobile close animation"
    assert tm.list_terminals()[0]["title"] == "Fix mobile close animation"
    assert tm.list_terminals()[0]["session_id"] == "sess-abc"

    clear_seq = format_osc7501_session("sess-new", title=None).encode("utf-8")
    tm._inspect_osc7501(t1, clear_seq)
    assert t1.session_id == "sess-new"
    assert t1.title is None

    # resolve_session_title: explicit name > first user message preview > None.
    assert (
        resolve_session_title(SimpleNamespace(name="Custom Name"), [{"role": "user", "content": "hi"}]) == "Custom Name"
    )
    assert (
        resolve_session_title(SimpleNamespace(name=None), [{"role": "user", "content": "Refactor auth flow"}])
        == "Refactor auth flow"
    )
    assert resolve_session_title(SimpleNamespace(name=None), []) is None


def test_terminal_status_osc7501_and_inbox_dismiss(tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    from quartz import herdr
    from quartz.server.app import create_app
    from quartz.server.auth import ServerAuth
    from quartz.server.terminal import LiveTerminal

    broker = EventBroker()
    tm = TerminalManager(default_cwd=tmp_path, broker=broker)
    t1 = LiveTerminal(term_id="term-1", cwd=tmp_path, pid=0, master_fd=-1)
    tm._terminals = {"term-1": t1}

    # Starts idle, not in inbox.
    assert tm.list_terminals()[0]["status"] == "idle"
    assert tm.list_terminals()[0]["in_inbox"] is False

    # Standard colon-delimited OSC 7501 working -> done -> error, including split chunks.
    tm._inspect_osc7501(t1, herdr.format_osc7501("working", title="quartz").encode("utf-8"))
    assert t1.status == "working"
    assert t1.in_inbox is False

    done_seq = herdr.format_osc7501("done", title="quartz", message="Completed in 2.4s").encode("utf-8")
    tm._inspect_osc7501(t1, done_seq[:12])
    tm._inspect_osc7501(t1, done_seq[12:])
    assert t1.status == "done"
    assert t1.status_message == "Completed in 2.4s"
    assert t1.in_inbox is True

    # Dismiss endpoint clears in_inbox without killing the terminal.
    app = create_app(tm, broker, ServerAuth(token=None, disabled=True))
    with TestClient(app) as client:
        res = client.post("/api/terminals/term-1/dismiss")
        assert res.status_code == 200
        assert res.json() == {"ok": True}
        assert t1.in_inbox is False
        assert t1.alive is True
        assert client.post("/api/terminals/missing/dismiss").status_code == 404

        # Error enters inbox again, and subsequent working clears it.
        tm._inspect_osc7501(t1, herdr.format_osc7501("error", title="quartz", message="Rate limited").encode("utf-8"))
        assert t1.status == "error"
        assert t1.status_message == "Rate limited"
        assert t1.in_inbox is True

        tm._inspect_osc7501(t1, herdr.format_osc7501("working", title="quartz").encode("utf-8"))
        assert t1.status == "working"
        assert t1.in_inbox is False


@pytest.mark.asyncio
async def test_event_broker_close_wakes_active_sse_subscribers() -> None:
    broker = EventBroker()
    frames: list[str] = []

    async def _consume() -> None:
        async for chunk in broker.subscribe_notifications(ping_interval_s=30.0):
            frames.append(chunk)

    consumer = asyncio.create_task(_consume())
    await asyncio.sleep(0.02)
    broker.publish_notification("turn_done", {"title": "Done", "body": "ok"})
    await asyncio.sleep(0.02)
    broker.close()

    await asyncio.wait_for(consumer, timeout=1.0)
    assert any("event: connected" in f for f in frames)
    assert any("event: turn_done" in f for f in frames)

    # New subscriptions after close terminate immediately without yielding.
    after_close = [chunk async for chunk in broker.subscribe_notifications(ping_interval_s=1.0)]
    assert after_close == []


def test_terminal_replay_ring_eviction_falls_back_to_full_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.server import terminal as term_mod
    from quartz.server.terminal import LiveTerminal

    monkeypatch.setattr(term_mod, "_RING_MAX_BYTES", 16)
    t = LiveTerminal(term_id="term-evict", cwd=tmp_path, pid=1, master_fd=-1)
    t.append_output(b"12345678")  # seq 1
    t.append_output(b"abcdefgh")  # seq 2
    t.append_output(b"ABCDEFGH")  # seq 3 -> evicts seq 1

    # Gap older than oldest retained seq (seq 2) falls back to full replay.
    data, mode = t.replay_bytes(after_seq=0)
    assert mode == "full"
    assert data == b"abcdefghABCDEFGH"

    # Cursor at seq 1 (oldest_seq - 1) still gets a clean delta of seq 2..3.
    delta, mode = t.replay_bytes(after_seq=1)
    assert mode == "delta"
    assert delta == b"abcdefghABCDEFGH"


@pytest.mark.asyncio
async def test_terminal_kill_falls_back_to_sigterm_when_process_ignores_exit(tmp_path: Path) -> None:
    cmd = ["python3", "-c", "import time; time.sleep(30)"]
    tm = TerminalManager(default_cwd=tmp_path, broker=EventBroker(), command=cmd)
    term = tm.create(cwd=str(tmp_path), cols=80, rows=24)
    assert tm.kill(term.term_id, grace_s=0.15) is True

    for _ in range(40):
        if not term.alive:
            break
        await asyncio.sleep(0.05)

    assert not term.alive
    await tm.close_all()


def test_server_preview_sandbox_csrf_and_external_symlink(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (workspace / "report.html").write_text("<script>alert(1)</script>", encoding="utf-8")
    (workspace / "bad_link.txt").symlink_to(outside)

    broker = EventBroker()
    cmd = ["python3", "-c", "import sys; sys.stdin.read()"]
    terminals = TerminalManager(default_cwd=workspace, broker=broker, command=cmd)
    auth = ServerAuth("secret-token")
    app = create_app(terminals=terminals, broker=broker, auth=auth, sessions_dir=tmp_path / "sessions")

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"token": "secret-token"}).status_code == 200

        # Cross-origin cookie-authenticated POST is rejected (CSRF guard)
        csrf_res = client.post(
            "/api/terminals",
            json={"cwd": str(workspace)},
            headers={"Origin": "http://127.0.0.1:3000"},
        )
        assert csrf_res.status_code == 403

        # Same-origin or header-authenticated POST succeeds
        created = client.post(
            "/api/terminals",
            json={"cwd": str(workspace)},
            headers={"Authorization": "Bearer secret-token"},
        )
        assert created.status_code == 201
        tid = created.json()["term_id"]

        # Preview sets sandbox allow-scripts CSP + nosniff (no allow-same-origin)
        prev = client.get(f"/api/terminals/{tid}/preview/report.html")
        assert prev.status_code == 200
        assert prev.headers.get("content-security-policy") == "sandbox allow-scripts"
        assert prev.headers.get("x-content-type-options") == "nosniff"

        # External symlink is skipped instead of failing the whole listing
        files_res = client.get(f"/api/terminals/{tid}/files")
        assert files_res.status_code == 200
        names = [e["name"] for e in files_res.json()["entries"]]
        assert "report.html" in names
        assert "bad_link.txt" not in names

        client.delete(f"/api/terminals/{tid}")


@pytest.mark.asyncio
async def test_subscribe_to_dead_terminal_emits_exit_and_closes(tmp_path: Path) -> None:
    from quartz.server.terminal import LiveTerminal

    tm = TerminalManager(default_cwd=tmp_path, broker=EventBroker())
    dead = LiveTerminal(term_id="term-dead", cwd=tmp_path, pid=0, master_fd=-1, alive=False, exit_code=0)
    tm._terminals[dead.term_id] = dead

    frames = [chunk async for chunk in tm.subscribe(dead.term_id, ping_interval_s=5.0)]
    assert len(frames) == 2
    assert "event: connected" in frames[0]
    assert "event: exit" in frames[1]
    assert '"exit_code": 0' in frames[1]


@pytest.mark.asyncio
async def test_streaming_upload_chunks_limit_and_temp_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.server import app as app_mod
    from quartz.server.files import save_uploaded_stream

    # Multi-chunk stream succeeds and leaves no temp files behind.
    chunks = iter([b"hello ", b"streamed ", b"world"])

    async def _read_ok(_size: int) -> bytes:
        return next(chunks, b"")

    saved = await save_uploaded_stream(tmp_path, "notes.txt", _read_ok, max_bytes=1024, chunk_size=8)
    assert saved.abs_path.read_bytes() == b"hello streamed world"
    assert saved.size == 20
    uploads_dir = tmp_path / ".quartz" / "uploads"
    assert list(uploads_dir.glob("*.tmp")) == []

    # Exceeding max_bytes aborts mid-stream and cleans up the temp file.
    big_chunks = iter([b"a" * 32, b"b" * 32, b"c" * 32])

    async def _read_too_big(_size: int) -> bytes:
        return next(big_chunks, b"")

    with pytest.raises(ValueError, match="limit"):
        await save_uploaded_stream(tmp_path, "too_big.bin", _read_too_big, max_bytes=48, chunk_size=32)
    assert list(uploads_dir.glob("*.tmp")) == []

    # HTTP upload endpoint enforces MAX_UPLOAD_BYTES and leaves no temp files on rejection.
    monkeypatch.setattr(app_mod, "MAX_UPLOAD_BYTES", 64)
    broker = EventBroker()
    cmd = ["python3", "-c", "import sys; sys.stdin.read()"]
    terminals = TerminalManager(default_cwd=tmp_path, broker=broker, command=cmd)
    app = create_app(terminals=terminals, broker=broker, auth=ServerAuth(token=None, disabled=True))

    with TestClient(app) as client:
        tid = client.post("/api/terminals", json={"cwd": str(tmp_path)}).json()["term_id"]
        res_ok = client.post(
            f"/api/terminals/{tid}/upload?inject=0",
            files=[("files", ("ok.txt", b"x" * 64, "text/plain"))],
        )
        assert res_ok.status_code == 201
        assert res_ok.json()["files"][0]["size"] == 64

        res_oversize = client.post(
            f"/api/terminals/{tid}/upload?inject=0",
            files=[("files", ("oversize.bin", b"y" * 65, "application/octet-stream"))],
        )
        assert res_oversize.status_code == 400
        assert "limit" in res_oversize.json()["error"].lower()
        assert list(uploads_dir.glob("*.tmp")) == []
        client.delete(f"/api/terminals/{tid}")


@pytest.mark.asyncio
async def test_sse_last_event_id_and_after_seq_idempotent_reconnect(tmp_path: Path) -> None:
    import json

    from quartz.server.terminal import LiveTerminal

    def _parse_connected(sse_text: str) -> tuple[str | None, dict[str, object]]:
        event_id: str | None = None
        for block in sse_text.strip().split("\n\n"):
            if "event: connected" not in block:
                continue
            for line in block.splitlines():
                if line.startswith("id: "):
                    event_id = line[4:].strip()
                elif line.startswith("data: "):
                    return event_id, json.loads(line[6:])
        raise AssertionError(f"No connected event found in SSE stream: {sse_text!r}")

    broker = EventBroker()
    tm = TerminalManager(default_cwd=tmp_path, broker=broker)
    term = LiveTerminal(term_id="term-sse", cwd=tmp_path, pid=0, master_fd=-1, alive=False, exit_code=0)
    term.append_output(b"line-1\n")  # seq 1
    term.append_output(b"line-2\n")  # seq 2
    tm._terminals[term.term_id] = term

    app = create_app(terminals=tm, broker=broker, auth=ServerAuth(token=None, disabled=True))
    with TestClient(app) as client:
        # Initial connect delivers full buffer and seq=2.
        r0 = client.get(f"/api/terminals/{term.term_id}/stream")
        assert r0.status_code == 200
        ev_id, payload = _parse_connected(r0.text)
        assert ev_id == "2"
        assert payload["replay_mode"] == "full"
        assert payload["seq"] == 2
        assert base64.b64decode(str(payload["replay_b64"])) == b"line-1\nline-2\n"

        # Idempotent reconnect with Last-Event-ID=2 duplicates nothing.
        r1 = client.get(f"/api/terminals/{term.term_id}/stream", headers={"Last-Event-ID": "2"})
        assert r1.status_code == 200
        ev_id, payload = _parse_connected(r1.text)
        assert ev_id == "2"
        assert payload["replay_mode"] == "delta"
        assert payload["replay_b64"] == ""

        # Missed events arrive while disconnected.
        term.append_output(b"line-3\n")  # seq 3
        term.append_output(b"line-4\n")  # seq 4

        # Reconnect with Last-Event-ID=2 (even if stale after_seq=0 is also passed) delivers only missed 3 & 4.
        r2 = client.get(
            f"/api/terminals/{term.term_id}/stream",
            params={"after_seq": "0"},
            headers={"Last-Event-ID": "2"},
        )
        assert r2.status_code == 200
        ev_id, payload = _parse_connected(r2.text)
        assert ev_id == "4"
        assert payload["replay_mode"] == "delta"
        assert payload["seq"] == 4
        assert base64.b64decode(str(payload["replay_b64"])) == b"line-3\nline-4\n"

        # Reconnecting again with after_seq=4 is idempotent (empty delta).
        r3 = client.get(f"/api/terminals/{term.term_id}/stream", params={"after_seq": "4"})
        assert r3.status_code == 200
        ev_id, payload = _parse_connected(r3.text)
        assert ev_id == "4"
        assert payload["replay_mode"] == "delta"
        assert payload["replay_b64"] == ""

    # Live reconnect: receives missed delta in connected, then live output without duplicating.
    live = LiveTerminal(term_id="term-live", cwd=tmp_path, pid=0, master_fd=-1, alive=True)
    live.append_output(b"a\n")  # seq 1
    live.append_output(b"b\n")  # seq 2
    tm._terminals[live.term_id] = live

    gen = tm.subscribe(live.term_id, after_seq=1, ping_interval_s=5.0)
    connected_frame = await anext(gen)
    ev_id, payload = _parse_connected(connected_frame)
    assert ev_id == "2"
    assert payload["replay_mode"] == "delta"
    assert base64.b64decode(str(payload["replay_b64"])) == b"b\n"

    s3 = live.append_output(b"c\n")
    live.broadcast("output", {"b64": base64.b64encode(b"c\n").decode("ascii"), "seq": s3}, event_id=str(s3))
    out_frame = await anext(gen)
    await gen.aclose()
    assert "id: 3\n" in out_frame
    assert "event: output\n" in out_frame
    out_data = json.loads(next(line[6:] for line in out_frame.splitlines() if line.startswith("data: ")))
    assert out_data["seq"] == 3
    assert base64.b64decode(out_data["b64"]) == b"c\n"


def test_auth_cookie_secure_flag_for_https_and_forwarded_proto(tmp_path: Path) -> None:
    broker = EventBroker()
    terminals = TerminalManager(default_cwd=tmp_path, broker=broker)
    app = create_app(terminals=terminals, broker=broker, auth=ServerAuth("secret-token"))

    # Plain HTTP localhost: Secure flag must be absent on login and logout.
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        login_http = client.post("/api/auth/login", json={"token": "secret-token"})
        assert login_http.status_code == 200
        cookie_http = login_http.headers.get("set-cookie", "")
        assert "quartz_token=secret-token" in cookie_http
        assert "; secure" not in cookie_http.lower()

        logout_http = client.post("/api/auth/logout")
        assert logout_http.status_code == 200
        assert "; secure" not in logout_http.headers.get("set-cookie", "").lower()

        # Behind Tailscale Serve / reverse proxy (X-Forwarded-Proto: https): Secure flag must be set.
        login_fwd = client.post(
            "/api/auth/login",
            json={"token": "secret-token"},
            headers={"X-Forwarded-Proto": "HTTPS, http"},
        )
        assert login_fwd.status_code == 200
        cookie_fwd = login_fwd.headers.get("set-cookie", "")
        assert "quartz_token=secret-token" in cookie_fwd
        assert "; secure" in cookie_fwd.lower()

        logout_fwd = client.post("/api/auth/logout", headers={"X-Forwarded-Proto": "https"})
        assert logout_fwd.status_code == 200
        assert "; secure" in logout_fwd.headers.get("set-cookie", "").lower()

    # Direct HTTPS scheme: Secure flag must be set on login and logout.
    with TestClient(app, base_url="https://quartz.tailnet.ts.net") as https_client:
        login_https = https_client.post("/api/auth/login", json={"token": "secret-token"})
        assert login_https.status_code == 200
        assert "; secure" in login_https.headers.get("set-cookie", "").lower()

        logout_https = https_client.post("/api/auth/logout")
        assert logout_https.status_code == 200
        assert "; secure" in logout_https.headers.get("set-cookie", "").lower()


def test_svg_preview_and_artifact_osc7501_endpoint(tmp_path: Path) -> None:
    import base64

    workspace = tmp_path / "repo"
    workspace.mkdir()
    reports = workspace / "reports"
    reports.mkdir()
    svg_file = reports / "diagram.svg"
    svg_file.write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>', encoding="utf-8")
    html_file = reports / "index.html"
    html_file.write_text("<h1>Hi</h1>", encoding="utf-8")

    broker = EventBroker()
    cmd = ["python3", "-c", "import sys; sys.stdin.read()"]
    terminals = TerminalManager(default_cwd=workspace, broker=broker, command=cmd)
    auth = ServerAuth("secret-token")
    app = create_app(terminals=terminals, broker=broker, auth=auth, sessions_dir=tmp_path / "sessions")

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"token": "secret-token"}).status_code == 200
        created = client.post(
            "/api/terminals",
            json={"cwd": str(workspace)},
            headers={"Authorization": "Bearer secret-token"},
        )
        assert created.status_code == 201
        tid = created.json()["term_id"]

        # SVG appears as previewable in /files and serves with image/svg+xml + sandbox allow-scripts
        listing = client.get(f"/api/terminals/{tid}/files?path=reports")
        assert listing.status_code == 200
        by_name = {e["name"]: e for e in listing.json()["entries"]}
        assert by_name["diagram.svg"]["mime_type"] == "image/svg+xml"
        assert by_name["diagram.svg"]["preview_url"] == f"/api/terminals/{tid}/preview/reports/diagram.svg"

        svg_prev = client.get(f"/api/terminals/{tid}/preview/reports/diagram.svg")
        assert svg_prev.status_code == 200
        assert svg_prev.headers.get("content-type", "").startswith("image/svg+xml")
        assert svg_prev.headers.get("content-security-policy") == "sandbox allow-scripts"

        # OSC 7501 state=artifact records workspace artifacts, deduplicates, rejects traversal
        term = terminals.get(tid)
        assert term is not None
        sub_q: asyncio.Queue[tuple[str, object, str | None]] = asyncio.Queue(maxsize=10)
        term.subscribers.add(sub_q)  # type: ignore[arg-type]

        def _osc(rel: str, name: str, mime: str, size: int) -> bytes:
            pb = base64.b64encode(rel.encode("utf-8")).decode("ascii")
            nb = base64.b64encode(name.encode("utf-8")).decode("ascii")
            return f"\x1b]7501;state=artifact;app=quartz;path_b64={pb};name_b64={nb};mime={mime};size={size}\x1b\\".encode(
                "ascii"
            )

        terminals._inspect_osc7501(term, _osc("reports/diagram.svg", "diagram.svg", "image/svg+xml", 49))
        terminals._inspect_osc7501(term, _osc("../escape.html", "escape.html", "text/html", 10))
        terminals._inspect_osc7501(term, _osc("reports/index.html", "Report", "text/html", 11))
        terminals._inspect_osc7501(term, _osc("reports/diagram.svg", "diagram.svg", "image/svg+xml", 55))

        res = client.get(f"/api/terminals/{tid}/artifacts")
        assert res.status_code == 200
        artifacts = res.json()["artifacts"]
        assert [a["rel_path"] for a in artifacts] == ["reports/diagram.svg", "reports/index.html"]
        assert artifacts[0]["size"] == 55
        assert artifacts[0]["is_svg"] is True
        assert artifacts[0]["preview_url"] == f"/api/terminals/{tid}/preview/reports/diagram.svg"
        assert artifacts[1]["name"] == "Report"
        assert artifacts[1]["is_html"] is True

        events = []
        while not sub_q.empty():
            events.append(sub_q.get_nowait())
        assert len(events) == 3
        assert all(ev.startswith("event: artifact\n") for ev in events)

        client.delete(f"/api/terminals/{tid}")


@pytest.mark.asyncio
async def test_terminal_spawn_exports_quartz_term_id(tmp_path: Path) -> None:
    broker = EventBroker()
    cmd = ["python3", "-c", "import os, sys; print('TID=' + os.environ.get('QUARTZ_TERM_ID', '')); sys.stdout.flush()"]
    terminals = TerminalManager(default_cwd=tmp_path, broker=broker, command=cmd)
    try:
        term = terminals.create(cwd=str(tmp_path))
        buf = b""
        for _ in range(40):
            await asyncio.sleep(0.05)
            buf = b"".join(chunk for _, chunk in term.ring)
            if f"TID={term.term_id}".encode() in buf:
                break
        assert f"TID={term.term_id}".encode() in buf
    finally:
        await terminals.close_all()


def test_scoped_preview_link_file_dir_and_expiry(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    reports = workspace / "reports"
    reports.mkdir()
    (workspace / "top.html").write_text("<h1>top</h1>", encoding="utf-8")
    (reports / "index.html").write_text("<h1>report</h1>", encoding="utf-8")
    (reports / "app.js").write_text("console.log('ok');", encoding="utf-8")
    (reports / ".env").write_text("SECRET=1", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    broker = EventBroker()
    cmd = ["python3", "-c", "import sys; sys.stdin.read()"]
    terminals = TerminalManager(default_cwd=workspace, broker=broker, command=cmd)
    auth = ServerAuth("secret-token")
    app = create_app(terminals=terminals, broker=broker, auth=auth, sessions_dir=tmp_path / "sessions")

    with TestClient(app) as client:
        headers = {"Authorization": "Bearer secret-token"}
        created = client.post("/api/terminals", json={"cwd": str(workspace)}, headers=headers)
        assert created.status_code == 201
        tid = created.json()["term_id"]

        # Minting requires auth
        unauth_mint = client.post(f"/api/terminals/{tid}/preview-link", json={"path": "reports/index.html"})
        assert unauth_mint.status_code == 401

        # Single-file grant works without cookies/auth header, blocks sibling & traversal
        file_mint = client.post(
            f"/api/terminals/{tid}/preview-link",
            json={"path": "reports/index.html"},
            headers=headers,
        )
        assert file_mint.status_code == 201
        file_url = file_mint.json()["url"]
        assert file_mint.json()["scope"] == "file"
        tok_file = file_url.split("/")[2]

        ok_resp = client.get(file_url)
        assert ok_resp.status_code == 200
        assert ok_resp.headers.get("content-security-policy") == "sandbox allow-scripts"
        assert ok_resp.headers.get("x-content-type-options") == "nosniff"
        assert ok_resp.headers.get("referrer-policy") == "no-referrer"
        assert ok_resp.headers.get("cache-control") == "private, max-age=60"
        assert client.get(f"/p/{tok_file}/reports/app.js").status_code == 404
        assert client.get(f"/p/{tok_file}/../outside.txt").status_code == 404
        assert client.get("/p/nonexistent-token/reports/index.html").status_code == 404

        # Dir-scoped grant allows sibling assets, blocks dotfiles & parent directory
        dir_mint = client.post(
            f"/api/terminals/{tid}/preview-link",
            json={"path": "reports/index.html", "scope": "dir"},
            headers=headers,
        )
        assert dir_mint.status_code == 201
        dir_url = dir_mint.json()["url"]
        tok_dir = dir_url.split("/")[2]

        assert client.get(dir_url).status_code == 200
        assert client.get(f"/p/{tok_dir}/reports/app.js").status_code == 200
        assert client.get(f"/p/{tok_dir}/reports/.env").status_code == 404
        assert client.get(f"/p/{tok_dir}/top.html").status_code == 404

        client.delete(f"/api/terminals/{tid}")


def test_stream_404_input_limit_and_logout_csrf(tmp_path: Path) -> None:
    from quartz.server.terminal import MAX_INPUT_BYTES

    broker = EventBroker()
    terminals = TerminalManager(default_cwd=tmp_path, broker=broker)
    app = create_app(terminals, broker, ServerAuth(token="secret-tok", disabled=False))

    with TestClient(app) as client:
        headers = {"Authorization": "Bearer secret-tok"}
        assert client.get("/api/terminals/missing/stream", headers=headers).status_code == 404

        oversized = "a" * (MAX_INPUT_BYTES + 1)
        resp = client.post("/api/terminals/missing/input", json={"data": oversized}, headers=headers)
        assert resp.status_code == 413

        client.cookies.set("quartz_token", "secret-tok")
        csrf_resp = client.post("/api/auth/logout", headers={"Origin": "https://evil.example"})
        assert csrf_resp.status_code == 403


def test_live_terminal_evicts_slow_subscriber_and_skips_utf8_cont_bytes(tmp_path: Path) -> None:
    import asyncio

    from quartz.server.terminal import LiveTerminal

    term = LiveTerminal(term_id="t-ring", cwd=tmp_path, pid=99999, master_fd=-1)
    q: asyncio.Queue[str | None] = asyncio.Queue(maxsize=1)
    term.subscribers.add(q)
    term.broadcast("output", {"b64": "YQ==", "seq": 1})
    term.broadcast("output", {"b64": "Yg==", "seq": 2})
    assert q not in term.subscribers
    assert q.get_nowait() is None

    # Leading UTF-8 continuation bytes (\x80\xbf) should be stripped on full replay.
    term.ring.clear()
    term.ring_bytes = 0
    term.append_output(b"\x80\xbfhello")
    replay, mode = term.replay_bytes()
    assert mode == "full"
    assert replay == b"hello"


def test_osc7501_preserves_trailing_partial_introducer_after_match(tmp_path: Path) -> None:
    from quartz.server.terminal import LiveTerminal

    broker = EventBroker()
    tm = TerminalManager(default_cwd=tmp_path, broker=broker)
    term = LiveTerminal(term_id="t-osc", cwd=tmp_path, pid=99999, master_fd=-1)
    tm._terminals[term.term_id] = term

    tm._inspect_osc7501(term, b"\x1b]7501;state=working\x07hello\x1b]75")
    assert term.status == "working"
    assert term._osc_carry == b"\x1b]75"

    tm._inspect_osc7501(term, b"01;state=idle\x07")
    assert term.status == "idle"
    assert term._osc_carry == b""
