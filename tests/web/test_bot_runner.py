"""Unit tests for Quartz Bots v2 runner, cron matching, poll triggers, and wakeup runs."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from quartz.bots import (
    BotIdentity,
    BotSpec,
    BotStore,
    TriggerConfig,
    WakeUpEvent,
    WakeUpsConfig,
)
from quartz.core.turn import TurnStatus
from quartz.web.bot_runner import BotRunner, cron_matches


def _make_cron_bot(bot_id: str = "cron-bot", expression: str = "*/5 * * * *") -> BotSpec:
    return BotSpec(
        id=bot_id,
        name="Cron Bot",
        identity=BotIdentity(goal="Run scheduled checks"),
        wakeups=WakeUpsConfig(
            triggers=[
                TriggerConfig(
                    id="t-cron",
                    type="cron",
                    expression=expression,
                    timezone="UTC",
                    instruction="Check status",
                )
            ],
            quiet_runs=True,
        ),
    )


def _make_poll_bot(bot_id: str = "poll-bot") -> BotSpec:
    return BotSpec(
        id=bot_id,
        name="Poll Bot",
        identity=BotIdentity(goal="Watch feed"),
        wakeups=WakeUpsConfig(
            triggers=[
                TriggerConfig(
                    id="t-poll",
                    type="poll",
                    poll_url="https://example.com/feed.json",
                    interval_seconds=60,
                    instruction="Inspect feed",
                )
            ],
            quiet_runs=True,
        ),
    )


def test_cron_matches_standard_and_sunday_aliases() -> None:
    dt_sun = datetime(2026, 4, 19, 9, 15, tzinfo=UTC)  # Sunday
    assert cron_matches("15 9 * * 0", dt_sun) is True
    assert cron_matches("15 9 * * 7", dt_sun) is True
    assert cron_matches("*/15 8-10 * * *", dt_sun) is True
    assert cron_matches("0 9 * * *", dt_sun) is False

    with pytest.raises(ValueError, match="5 fields"):
        cron_matches("* * *", dt_sun)


@pytest.mark.asyncio
async def test_runner_ticks_cron_and_records_wakeup_run(tmp_path: Path) -> None:
    store = BotStore(tmp_path)
    store.create_bot(_make_cron_bot())

    seen: list[WakeUpEvent] = []

    async def _run(bot: BotSpec, event: WakeUpEvent) -> tuple[TurnStatus, str]:
        seen.append(event)
        return TurnStatus.OK, "All checks green"

    runner = BotRunner(store, run_wakeup=_run, max_concurrent=2, tick_interval_s=0.05)
    dt = datetime(2026, 4, 19, 10, 5, tzinfo=UTC)
    await runner.tick_once(now=dt)
    # Same minute should deduplicate.
    await runner.tick_once(now=dt)
    assert runner.queue_depth == 1

    started = await runner.dispatch_available()
    assert started == 1
    await asyncio.sleep(0.05)

    assert len(seen) == 1
    assert seen[0].source == "cron"
    assert seen[0].trust_level == "owner"

    runs = store.list_wakeup_runs("cron-bot")
    assert len(runs) == 1
    assert runs[0].status == "ok"
    assert runs[0].summary == "All checks green"
    assert runs[0].finished_at is not None


@pytest.mark.asyncio
async def test_runner_marks_quiet_noop_status(tmp_path: Path) -> None:
    store = BotStore(tmp_path)
    store.create_bot(_make_cron_bot())

    async def _run(bot: BotSpec, event: WakeUpEvent) -> tuple[TurnStatus, str]:
        return TurnStatus.OK, "NO_OP"

    runner = BotRunner(store, run_wakeup=_run)
    await runner.tick_once(now=datetime(2026, 4, 19, 10, 10, tzinfo=UTC))
    await runner.dispatch_available()
    await asyncio.sleep(0.05)

    runs = store.list_wakeup_runs("cron-bot")
    assert len(runs) == 1
    assert runs[0].status == "quiet_noop"


@pytest.mark.asyncio
async def test_runner_polls_untrusted_payload_and_respects_interval(tmp_path: Path) -> None:
    store = BotStore(tmp_path)
    store.create_bot(_make_poll_bot())

    seen: list[WakeUpEvent] = []

    async def _fetch(url: str) -> str:
        return f"fetched:{url}"

    async def _run(bot: BotSpec, event: WakeUpEvent) -> tuple[TurnStatus, str]:
        seen.append(event)
        return TurnStatus.OK, "processed"

    runner = BotRunner(store, run_wakeup=_run, fetch_poll_url=_fetch)
    t0 = datetime(2026, 4, 19, 10, 0, 0, tzinfo=UTC)
    await runner.tick_once(now=t0)
    # Within 60s interval -> should not re-poll.
    await runner.tick_once(now=datetime(2026, 4, 19, 10, 0, 30, tzinfo=UTC))
    assert runner.queue_depth == 1

    await runner.dispatch_available()
    await asyncio.sleep(0.05)
    assert len(seen) == 1
    assert seen[0].source == "poll"
    assert seen[0].trust_level == "untrusted"
    assert "fetched:https://example.com/feed.json" in seen[0].payload


@pytest.mark.asyncio
async def test_runner_skips_disabled_bot_and_releases_slot_on_waiting_permission(
    tmp_path: Path,
) -> None:
    store = BotStore(tmp_path)
    store.create_bot(_make_cron_bot("bot-a"))
    store.set_enabled("bot-a", False)

    runner = BotRunner(store)
    await runner.tick_once(now=datetime(2026, 4, 19, 10, 15, tzinfo=UTC))
    assert runner.queue_depth == 0

    store.set_enabled("bot-a", True)

    async def _park(bot: BotSpec, event: WakeUpEvent) -> tuple[TurnStatus, str]:
        return TurnStatus.WAITING_PERMISSION, "waiting approval: git push"

    runner2 = BotRunner(store, run_wakeup=_park, max_concurrent=1)
    runner2.enqueue_wakeup(
        WakeUpEvent(
            event_id="ev-1",
            bot_id="bot-a",
            source="quartz",
            sender="user",
            thread_key="t1",
            trust_level="owner",
            payload="push branch",
        )
    )
    await runner2.dispatch_available()
    await asyncio.sleep(0.05)
    assert runner2.active_count == 0
    runs = store.list_wakeup_runs("bot-a")
    assert runs[0].status == "waiting_permission"
