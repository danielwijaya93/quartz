"""Tests for /api/bot/schedules routes and BotScheduler proactive summary pushes."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from quartz.bots.schedules import BotScheduleStore
from quartz.bots.store import BotConfig, BotStore
from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.core.session import Session
from quartz.web.app import create_app
from quartz.web.bot_scheduler import BotScheduler


class _StubPushStore:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def subscription_count(self) -> int:
        return 1

    def send_async(self, payload: dict[str, Any]) -> None:
        self.sent.append(payload)


class _StubKernel:
    dirty = False
    closed = False

    def interrupt(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


def test_bot_schedules_http_crud(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("QUARTZ_BOT_DIR", str(tmp_path / "bot"))

    def build(_sid: str | None, cwd: Path | None = None) -> tuple[AgentRuntime, bool]:
        root = cwd or tmp_path
        session = Session.create(root, sessions_dir=tmp_path / "sessions")
        rt = AgentRuntime(
            cwd=root,
            kernel=_StubKernel(),  # type: ignore[arg-type]
            client=object(),  # type: ignore[arg-type]
            provider_name="stub",
            model="stub",
            effort="medium",
            system_prompt="stub",
            active_session=session,
            messages=[],
            usage_stats=TurnUsage(),
            max_context_tokens=128_000,
            compact_reserve_tokens=16_384,
            keep_recent_tokens=32_000,
            transport="web",
        )
        return rt, False

    app = create_app(build=build, cwd=tmp_path, auth_token=None)
    client = TestClient(app)

    # Create schedule
    res = client.post(
        "/api/bot/schedules",
        json={
            "name": "PR Heartbeat",
            "scheduleText": "every 30 minutes",
            "prompt": "Check open PRs",
        },
    )
    assert res.status_code == 200
    sched = res.json()["schedule"]
    assert sched["cron"] == "*/30 * * * *"
    sid = sched["id"]

    # Invalid schedule -> 400
    bad = client.post(
        "/api/bot/schedules",
        json={"name": "Bad", "scheduleText": "whenever you feel like it", "prompt": "hi"},
    )
    assert bad.status_code == 400

    # List includes created schedule
    listed = client.get("/api/bot/schedules")
    assert listed.status_code == 200
    assert [s["id"] for s in listed.json()["schedules"]] == [sid]

    # Pause schedule
    patched = client.patch(f"/api/bot/schedules/{sid}", json={"enabled": False})
    assert patched.status_code == 200
    assert patched.json()["schedule"]["enabled"] is False

    # Delete schedule
    deleted = client.delete(f"/api/bot/schedules/{sid}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True

    # Missing schedule -> 404
    assert client.delete(f"/api/bot/schedules/{sid}").status_code == 404


@pytest.mark.asyncio
async def test_bot_scheduler_tick_runs_due_schedule_and_pushes_summary(tmp_path: Path) -> None:
    bot_dir = tmp_path / "bot"
    bot_store = BotStore(bot_dir)
    bot_store.save_config(BotConfig(name="Imu", push_notifications=True))
    sched_store = BotScheduleStore(bot_dir)
    sched = sched_store.create(
        name="Morning Digest",
        schedule_text="every 30 minutes",
        prompt="Summarize today's priorities.",
    )
    # Force due immediately
    sched_store.update(sched.id, enabled=True)
    items = sched_store.list_schedules()
    items[0].next_run_at = time.time() - 5
    sched_store._save_all(items)

    push_stub = _StubPushStore()

    class _FakeRuntime:
        system_prompt = "base"
        client = object()
        provider_name = "stub"
        model = "stub"
        effort = "medium"
        max_context_tokens = 128_000
        kernel = _StubKernel()

        def __init__(self) -> None:
            self.messages: list[dict[str, Any]] = []

    class _FakeWs:
        turn_running = False
        runtime = _FakeRuntime()

        async def start_turn_async(
            self,
            text: str,
            _images: list[Any],
            *,
            on_done: Any = None,
        ) -> str:
            self.runtime.messages.append({"role": "user", "content": text})
            self.runtime.messages.append(
                {"role": "assistant", "content": "All CI checks are green; 1 PR ready for review."}
            )
            if callable(on_done):
                on_done()
            return "turn-1"

    fake_ws = _FakeWs()

    class _FakeManager:
        def get_or_load_session(self, _sid: str) -> Any:
            return fake_ws

    class _FakeSidebar:
        def rename_if_unset(self, _sid: str, _name: str) -> None:
            return None

    class _FakeCtx:
        manager = _FakeManager()

        def sidebar(self) -> Any:
            return _FakeSidebar()

        def push_store(self) -> Any:
            return push_stub

    scheduler = BotScheduler(
        _FakeCtx(),
        bot_store=bot_store,
        schedule_store=sched_store,
    )
    triggered = await scheduler.tick()
    assert triggered == [sched.id]

    updated = sched_store.get(sched.id)
    assert updated is not None
    assert updated.last_status == "ok"
    assert updated.last_summary == "All CI checks are green; 1 PR ready for review."

    # Option B: always sends a short summary push notification after every run
    assert len(push_stub.sent) == 1
    assert push_stub.sent[0]["title"] == "Imu · Morning Digest"
    assert "All CI checks are green" in push_stub.sent[0]["body"]
