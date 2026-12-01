"""Red-first tests for SQLite SessionIndex, FTS5 search, and /api/sessions/search."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from quartz.core.session import ORIGIN_CLI, ORIGIN_WEB, Session
from quartz.core.session_index import SessionIndex
from quartz.storage import QuartzDB
from quartz.web.app import create_app


def _write_session(
    sessions_dir: Path,
    session_id: str,
    cwd: Path,
    messages: list[dict[str, object]],
    *,
    origin: str = ORIGIN_WEB,
) -> Path:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / f"{session_id}.jsonl"
    lines = [json.dumps({"type": "meta", "cwd": str(cwd.resolve()), "origin": origin})]
    for msg in messages:
        lines.append(json.dumps({"type": "message", "message": msg}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestSessionIndex:
    def test_sync_and_fts5_search_and_incremental_updates(self, tmp_path: Path) -> None:
        sessions_dir = tmp_path / "sessions"
        ws_a = tmp_path / "proj-a"
        ws_b = tmp_path / "proj-b"
        ws_a.mkdir()
        ws_b.mkdir()

        p1 = _write_session(
            sessions_dir,
            "20260401-100000-aaaaaa",
            ws_a,
            [
                {"role": "user", "content": "Help me migrate Quartz bots to SQLite WAL mode"},
                {"role": "assistant", "content": "Sure, let's enable PRAGMA journal_mode=WAL."},
            ],
            origin=ORIGIN_WEB,
        )
        _write_session(
            sessions_dir,
            "20260401-110000-bbbbbb",
            ws_b,
            [
                {"role": "user", "content": "Fix C++ compiler flags and foo-bar parser"},
                {"role": "assistant", "content": "Updated CMakeLists.txt for foo-bar."},
            ],
            origin=ORIGIN_CLI,
        )

        with QuartzDB(tmp_path / "index.db") as db:
            idx = SessionIndex(db)
            rows, next_cursor = idx.list_all(sessions_dir, limit=None)
            assert next_cursor is None
            assert {r["sessionId"] for r in rows} == {
                "20260401-100000-aaaaaa",
                "20260401-110000-bbbbbb",
            }

            # FTS5 keyword search
            hits = idx.search(sessions_dir, "SQLite WAL")
            assert [h["sessionId"] for h in hits] == ["20260401-100000-aaaaaa"]
            assert hits[0]["snippet"]

            # Punctuation / FTS5 operator characters must NEVER raise syntax errors
            hits_punct = idx.search(sessions_dir, 'foo-bar c++ "parser: *')
            assert any(h["sessionId"] == "20260401-110000-bbbbbb" for h in hits_punct)

            # Empty/whitespace query returns empty list safely
            assert idx.search(sessions_dir, "   ") == []

            # CWD filtering
            hits_cwd = idx.search(sessions_dir, "WAL", cwd=ws_b)
            assert hits_cwd == []

            # Deleting a .jsonl removes it from index and FTS5 on next sync
            p1.unlink()
            assert idx.search(sessions_dir, "SQLite WAL") == []
            rows_after, _ = idx.list_all(sessions_dir, limit=None)
            assert [r["sessionId"] for r in rows_after] == ["20260401-110000-bbbbbb"]

    def test_session_search_classmethod_and_http_route(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions_dir = tmp_path / "sessions"
        ws = tmp_path / "workspace"
        ws.mkdir()
        monkeypatch.setenv("SESSION_DIR", str(sessions_dir))
        monkeypatch.setenv("QUARTZ_DB_PATH", str(tmp_path / "quartz.db"))

        _write_session(
            sessions_dir,
            "20260402-120000-cccccc",
            ws,
            [
                {"role": "user", "content": "Investigate kubernetes pod eviction"},
                {"role": "assistant", "content": "Checking OOMKilled events."},
            ],
            origin=ORIGIN_WEB,
        )

        # Core classmethod works directly
        core_hits = Session.search("kubernetes", sessions_dir=sessions_dir)
        assert len(core_hits) == 1
        assert core_hits[0]["sessionId"] == "20260402-120000-cccccc"

        # HTTP endpoint works end-to-end
        app = create_app(build=lambda _cwd: None, cwd=ws)  # type: ignore[arg-type]
        client = TestClient(app)
        resp = client.get("/api/sessions/search", params={"q": "OOMKilled"})
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["results"]) == 1
        assert body["results"][0]["sessionId"] == "20260402-120000-cccccc"
        assert body["query"] == "OOMKilled"

    def test_incremental_tail_sync_keyset_pagination_and_rowid_alignment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os
        import time

        from quartz.core import session_index as si

        sessions_dir = tmp_path / "sessions"
        ws = tmp_path / "ws"
        ws.mkdir()

        s1 = Session.create(ws, sessions_dir=sessions_dir, origin=ORIGIN_WEB)
        s1.save_messages([{"role": "user", "content": "alpha topic"}])
        s2 = Session.create(ws, sessions_dir=sessions_dir, origin=ORIGIN_WEB)
        s2.save_messages([{"role": "user", "content": "beta topic"}])
        s3 = Session.create(ws, sessions_dir=sessions_dir, origin=ORIGIN_WEB)
        s3.save_messages([{"role": "user", "content": "gamma topic"}])

        now = time.time()
        os.utime(s1.jsonl_path, (now - 30, now - 30))
        os.utime(s2.jsonl_path, (now - 20, now - 20))
        os.utime(s3.jsonl_path, (now - 10, now - 10))

        # get_session_index caches its instance per DB path so _existing_cache persists across calls.
        idx_a = si.get_session_index(sessions_dir)
        idx_b = si.get_session_index(sessions_dir)
        assert idx_a is idx_b

        # Keyset pagination returns non-overlapping pages in newest-first order.
        page1, cursor1 = idx_a.list_all(sessions_dir, limit=2)
        assert [r["sessionId"] for r in page1] == [s3.id, s2.id]
        assert cursor1 == s2.id
        page2, cursor2 = idx_a.list_all(sessions_dir, cursor=cursor1, limit=2)
        assert [r["sessionId"] for r in page2] == [s1.id]
        assert cursor2 is None
        # Unknown cursor returns empty page cleanly.
        assert idx_a.list_all(sessions_dir, cursor="does-not-exist", limit=2) == ([], None)

        # Verify sessions_fts rowids match sessions_index rowids (O(log N) deletes).
        pairs = idx_a._db.read_connection().execute(
            "SELECT i.rowid, f.rowid FROM sessions_index i JOIN sessions_fts f ON i.session_id = f.session_id"
        ).fetchall()
        assert len(pairs) == 3
        assert all(int(r[0]) == int(r[1]) for r in pairs)

        # Appending a new message + meta_patch uses tail delta without full JSONL re-parse!
        full_parse_calls = 0
        orig_full = si._parse_jsonl_for_index

        def _counting_full(path: Path, st: os.stat_result):
            nonlocal full_parse_calls
            full_parse_calls += 1
            return orig_full(path, st)

        monkeypatch.setattr(si, "_parse_jsonl_for_index", _counting_full)
        s1.save_messages(
            [
                {"role": "user", "content": "alpha topic"},
                {"role": "assistant", "content": "delta unique keyword"},
            ]
        )
        s1.set_name("renamed-via-patch")
        hits = idx_a.search(sessions_dir, "delta unique")
        assert [h["sessionId"] for h in hits] == [s1.id]
        assert full_parse_calls == 0

        cwd_list = idx_a.list_for_cwd(sessions_dir, ws)
        by_id = {row["id"]: row for row in cwd_list}
        assert by_id[s1.id]["name"] == "renamed-via-patch"
        assert by_id[s1.id]["message_count"] == 2
