"""Tests for on-demand FTS5 history search and session transcript reading."""

from __future__ import annotations

from pathlib import Path

from quartz.core.session import Session
from quartz.core.session_index import get_session_index
from quartz.kernel.history import list_sessions, read_session, search_history


def test_search_history_and_read_session(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    s1 = Session.create(proj_a, sessions_dir=sessions_dir)
    s1.set_name("Tailscale Setup")
    s1.save_messages(
        [
            {"role": "user", "content": "How do we expose quartz-web on tailscale?"},
            {"role": "assistant", "content": "Bind quartz-web to the tailscale IP 100.64.0.1."},
        ]
    )

    s2 = Session.create(proj_b, sessions_dir=sessions_dir)
    s2.set_name("Watchlist")
    s2.save_messages(
        [
            {"role": "user", "content": "Track NVDA and AAPL in morning briefing."},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Added NVDA and AAPL."},
                    {"type": "tool_use", "name": "write"},
                ],
            },
        ]
    )

    # Sync FTS5 index into the DB alongside sessions_dir
    idx = get_session_index(sessions_dir)
    idx.sync_dir(sessions_dir)
    db_path = idx._db.path

    listed = list_sessions(limit=10, db_path=db_path)
    assert len(listed) == 2
    assert {item["sessionId"] for item in listed} == {s1.id, s2.id}

    filtered = list_sessions(limit=10, cwd=str(proj_a), db_path=db_path)
    assert [item["sessionId"] for item in filtered] == [s1.id]

    hits = search_history("tailscale", db_path=db_path)
    assert len(hits) == 1
    assert hits[0]["sessionId"] == s1.id
    assert "tailscale" in hits[0]["snippet"].lower()

    loaded = read_session(s2.id, sessions_dir=sessions_dir)
    assert loaded["sessionId"] == s2.id
    assert loaded["title"] == "Watchlist"
    assert loaded["totalMessages"] == 2
    assert loaded["messages"][0]["role"] == "user"
    assert "NVDA" in loaded["messages"][0]["text"]
    assert "[tool_use: write]" in loaded["messages"][1]["text"]

    tail = read_session(s2.id, limit=1, offset=-1, sessions_dir=sessions_dir)
    assert tail["offset"] == 1
    assert len(tail["messages"]) == 1
    assert tail["messages"][0]["role"] == "assistant"
