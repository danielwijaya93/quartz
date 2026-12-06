"""Tests for multi-bot /api/bots endpoints and multi-bot BotScheduler."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from quartz.bots import BotRegistry, BotScheduleStore
from quartz.core.session import Session
from quartz.web.app import create_app
from quartz.web.bot_scheduler import BotScheduler


def _make_app(tmp_path: Path) -> Any:
    def _build(_sid: str | None, _cwd: Path | None = None, **_kwargs: Any) -> tuple[Any, bool]:
        return SimpleNamespace(
            cwd=tmp_path,
            system_prompt="base",
            active_session=SimpleNamespace(id="sess-main", messages=[]),
            kernel=SimpleNamespace(close=lambda: None),
            messages=[],
            watcher_service=None,
        ), False

    return create_app(build=_build, cwd=tmp_path, dev=True)


def test_multi_bot_crud_unique_names_and_keep_session_on_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("QUARTZ_BOTS_DIR", str(tmp_path / "bots"))
    monkeypatch.setenv("QUARTZ_BOT_DIR", str(tmp_path / "legacy-bot"))

    app = _make_app(tmp_path)
    with TestClient(app) as client:
        r_list = client.get("/api/bots")
        assert r_list.status_code == 200
        bots = r_list.json()["bots"]
        assert len(bots) == 1
        assert bots[0]["config"]["name"] == "Imu"

        r_create = client.post(
            "/api/bots",
            json={"name": "Research", "agentsMd": "# Research Bot\n", "richUi": False},
        )
        assert r_create.status_code == 201
        created = r_create.json()
        bot_id = created["config"]["id"]
        sid = created["config"]["sessionId"]
        assert created["config"]["name"] == "Research"
        assert created["config"]["richUi"] is False
        assert created["agentsMd"] == "# Research Bot\n"

        # Case-insensitive duplicate name rejected with 409
        r_dup = client.post("/api/bots", json={"name": "research"})
        assert r_dup.status_code == 409

        # Per-bot schedules
        r_sched = client.post(
            f"/api/bots/{bot_id}/schedules",
            json={"name": "Daily Digest", "scheduleText": "daily at 9am", "prompt": "Digest"},
        )
        assert r_sched.status_code == 200
        sched_id = r_sched.json()["schedule"]["id"]
        assert len(client.get(f"/api/bots/{bot_id}/schedules").json()["schedules"]) == 1
        assert len(client.get("/api/bots/default/schedules").json()["schedules"]) == 0
        assert client.delete(f"/api/bots/{bot_id}/schedules/{sched_id}").status_code == 200

        # Delete bot keeps its chat session in archive
        r_del = client.delete(f"/api/bots/{bot_id}")
        assert r_del.status_code == 200
        assert len(client.get("/api/bots").json()["bots"]) == 1
        loaded_sess, _ = Session.load(sid)
        assert loaded_sess.id == sid


async def test_multi_bot_scheduler_ticks_all_bots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("QUARTZ_BOTS_DIR", str(tmp_path / "bots"))
    monkeypatch.setenv("QUARTZ_BOT_DIR", str(tmp_path / "legacy-bot"))

    reg = BotRegistry()
    s1, _ = reg.list_bots()[0]
    s2, _ = reg.create_bot(name="Monitor")

    sched1 = BotScheduleStore(s1.root).create(name="S1", schedule_text="every 10m", prompt="P1")
    sched2 = BotScheduleStore(s2.root).create(name="S2", schedule_text="every 10m", prompt="P2")

    due_ts = max(sched1.next_run_at or 0.0, sched2.next_run_at or 0.0) + 60.0

    started_prompts: list[str] = []

    class _FakeWS:
        turn_running = False
        runtime = SimpleNamespace(
            cwd=tmp_path,
            system_prompt="base",
            client=None,
            provider_name="openai",
            model="gpt-5",
            effort="medium",
            max_context_tokens=1000,
            kernel=SimpleNamespace(),
            messages=[],
        )

        async def start_turn_async(self, prompt_text: str, _images: list[Any], *, on_done: Any = None) -> None:
            started_prompts.append(prompt_text)
            if on_done:
                on_done()

    fake_ctx = SimpleNamespace(
        cwd=tmp_path,
        sidebar=lambda: SimpleNamespace(rename_if_unset=lambda *_a: None),
        manager=SimpleNamespace(get_or_load_session=lambda _sid: _FakeWS()),
        push_store=lambda: SimpleNamespace(subscription_count=lambda: 0),
    )

    scheduler = BotScheduler(fake_ctx)
    triggered = await scheduler.tick(now=due_ts)
    assert set(triggered) == {sched1.id, sched2.id}
    assert len(started_prompts) == 2
