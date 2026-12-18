"""Tests for the `/usage` slash command (session and historical analytics)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from quartz.core.commands import COMMAND_REGISTRY, CommandResult
from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.core.session import Session
from quartz.storage.db import close_shared_dbs
from quartz.storage.usage import UsageRecord, record_usage_event


@pytest.fixture(autouse=True)
def _isolated_usage_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Give each test its own SQLite database so usage_events never leak across tests."""
    close_shared_dbs()
    monkeypatch.setenv("QUARTZ_DB_PATH", str(tmp_path / "quartz.db"))
    monkeypatch.setenv("SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    try:
        yield
    finally:
        close_shared_dbs()


def _make_rt(tmp_path: Path, *, usage: TurnUsage | None = None, turn_count: int = 0) -> AgentRuntime:
    rt = AgentRuntime(
        cwd=tmp_path,
        kernel=SimpleNamespace(),  # type: ignore[arg-type]
        client=SimpleNamespace(),  # type: ignore[arg-type]
        provider_name="deepseek",
        model="deepseek-flash",
        effort="high",
        system_prompt="You are helpful.",
        active_session=Session.create(tmp_path),
        messages=[{"role": "user", "content": "hello"}],
        usage_stats=usage if usage is not None else TurnUsage(),
        max_context_tokens=128_000,
        compact_reserve_tokens=16_384,
        keep_recent_tokens=32_000,
        verbose=False,
        plain_output=True,
        headless=True,
    )
    rt.turn_count = turn_count
    return rt


def _run_usage(rt: AgentRuntime, arg: str = "") -> CommandResult:
    cmd = COMMAND_REGISTRY.get("/usage")
    assert cmd is not None and cmd.handler is not None
    result = cmd.handler(rt, arg)
    assert isinstance(result, CommandResult)
    return result


def test_usage_session_default_shows_multi_model_breakdown_and_cache_hit(tmp_path: Path) -> None:
    usage = TurnUsage(
        prompt_tokens=2_000,
        completion_tokens=400,
        cached_tokens=1_000,
        total_prompt_tokens=3_500,
        total_completion_tokens=700,
        total_cached_tokens=1_400,
        last_cost_usd=0.002,
        total_cost_usd=0.012,
    )
    rt = _make_rt(tmp_path, usage=usage, turn_count=2)
    sid = rt.active_session.id

    assert record_usage_event(
        UsageRecord(
            session_id=sid,
            provider="google",
            model="gemini-4-hydrogen",
            input_tokens=1_500,
            output_tokens=300,
            cache_read_tokens=400,
            cost_usd=0.010,
        )
    )
    assert record_usage_event(
        UsageRecord(
            session_id=sid,
            provider="deepseek",
            model="deepseek-flash",
            input_tokens=2_000,
            output_tokens=400,
            cache_read_tokens=1_000,
            cost_usd=0.002,
        )
    )
    # Different session must not appear in current session breakdown.
    assert record_usage_event(
        UsageRecord(
            session_id="other-session",
            provider="openai",
            model="gpt-5",
            input_tokens=9_000,
            output_tokens=1_000,
            cache_read_tokens=0,
            cost_usd=0.99,
        )
    )

    res = _run_usage(rt)
    assert res.kind == "text"
    assert res.title == ""
    assert "Last context:" in res.body
    assert "40.0% cache hit" in res.body
    assert "Session cost:  $0.012 ($0.0060/call across 2 calls)" in res.body
    assert "By model:" in res.body
    assert "google/gemini-4-hydrogen" in res.body
    assert "deepseek/deepseek-flash" in res.body
    assert "openai/gpt-5" not in res.body
    # Higher-cost model should appear before lower-cost model.
    assert res.body.index("google/gemini-4-hydrogen") < res.body.index("deepseek/deepseek-flash")


def test_usage_session_falls_back_to_in_memory_stats_when_db_empty(tmp_path: Path) -> None:
    usage = TurnUsage(
        prompt_tokens=1_000,
        completion_tokens=200,
        cached_tokens=500,
        total_prompt_tokens=2_000,
        total_completion_tokens=400,
        total_cached_tokens=1_000,
        last_cost_usd=0.005,
        total_cost_usd=0.010,
    )
    rt = _make_rt(tmp_path, usage=usage, turn_count=2)

    res = _run_usage(rt)
    assert res.kind == "text"
    assert "50.0% cache hit" in res.body
    assert "$0.0050/turn across 2 turns" in res.body
    assert "By model:" in res.body
    assert "deepseek/deepseek-flash" in res.body


def test_usage_7d_shows_period_over_period_delta_and_breakdown(tmp_path: Path) -> None:
    rt = _make_rt(tmp_path)
    now = time.time()
    day = 86_400.0

    # Prior 7d window (10 days ago): $0.010
    assert record_usage_event(
        UsageRecord(
            ts=now - 10 * day,
            session_id="old-sess",
            provider="google",
            model="gemini-4-hydrogen",
            input_tokens=1_000,
            output_tokens=200,
            cache_read_tokens=200,
            cost_usd=0.010,
        )
    )
    # Current 7d window (2 days ago + 1 day ago): $0.015 (+50.0% vs prior 7d)
    assert record_usage_event(
        UsageRecord(
            ts=now - 2 * day,
            session_id="recent-1",
            provider="google",
            model="gemini-4-hydrogen",
            input_tokens=2_000,
            output_tokens=300,
            cache_read_tokens=1_000,
            cost_usd=0.010,
        )
    )
    assert record_usage_event(
        UsageRecord(
            ts=now - 1 * day,
            session_id="recent-2",
            provider="deepseek",
            model="deepseek-flash",
            input_tokens=2_000,
            output_tokens=500,
            cache_read_tokens=1_000,
            cost_usd=0.005,
        )
    )

    res = _run_usage(rt, "7d")
    assert res.kind == "text"
    assert "Usage (last 7d):" in res.body
    assert "4,000 in / 800 out / 2,000 cached (50.0% cache hit)" in res.body
    assert "$0.015 ($0.0075/call across 2 calls)" in res.body
    assert "+$0.0050 (+50.0%) vs prior 7d ($0.010)" in res.body
    assert "google/gemini-4-hydrogen" in res.body
    assert "deepseek/deepseek-flash" in res.body


def test_usage_7d_and_all_empty_state(tmp_path: Path) -> None:
    rt = _make_rt(tmp_path)

    res_7d = _run_usage(rt, "7d")
    assert res_7d.kind == "text"
    assert "Usage (last 7d): no recorded usage events." in res_7d.body

    res_all = _run_usage(rt, "all")
    assert res_all.kind == "text"
    assert "Usage (all time): no recorded usage events." in res_all.body


def test_usage_all_aggregates_across_all_history_and_validates_args(tmp_path: Path) -> None:
    rt = _make_rt(tmp_path)
    now = time.time()
    day = 86_400.0

    assert record_usage_event(
        UsageRecord(
            ts=now - 60 * day,
            session_id="ancient",
            provider="anthropic",
            model="claude-sonnet-4",
            input_tokens=1_000,
            output_tokens=500,
            cache_read_tokens=0,
            cost_usd=0.050,
        )
    )
    assert record_usage_event(
        UsageRecord(
            ts=now - 1 * day,
            session_id="recent",
            provider="deepseek",
            model="deepseek-flash",
            input_tokens=1_000,
            output_tokens=200,
            cache_read_tokens=500,
            cost_usd=0.005,
        )
    )

    res_all = _run_usage(rt, "all")
    assert res_all.kind == "text"
    assert "Usage (all time):" in res_all.body
    assert "$0.055" in res_all.body
    assert "25.0% cache hit" in res_all.body
    assert "anthropic/claude-sonnet-4" in res_all.body
    assert "deepseek/deepseek-flash" in res_all.body
    assert "Change:" not in res_all.body

    bad_zero = _run_usage(rt, "0d")
    assert bad_zero.kind == "error"

    bad_arg = _run_usage(rt, "weekly")
    assert bad_arg.kind == "error"
    assert "Usage: /usage" in bad_arg.body
