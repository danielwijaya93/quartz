"""Tests for usage_events persistence and aggregation in quartz.db."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from quartz.storage.db import QuartzDB
from quartz.storage.usage import (
    UsageRecord,
    get_session_usage_by_model,
    get_session_usage_summary,
    get_usage_by_model,
    get_usage_record_failure_count,
    get_usage_summary,
    record_usage_event,
    reset_usage_record_failure_count,
)


def test_record_and_query_session_and_global_usage(tmp_path: Path) -> None:
    db = QuartzDB(tmp_path / "quartz.db")
    try:
        assert record_usage_event(
            UsageRecord(
                ts=1000.0,
                session_id="sess-1",
                provider="google",
                model="gemini-4-hydrogen",
                input_tokens=1000,
                output_tokens=200,
                cache_read_tokens=400,
                cost_usd=0.00243,
            ),
            db=db,
        )
        assert record_usage_event(
            UsageRecord(
                ts=1010.0,
                session_id="sess-1",
                provider="google",
                model="gemini-4-hydrogen",
                input_tokens=500,
                output_tokens=100,
                cache_read_tokens=0,
                cost_usd=0.0015,
            ),
            db=db,
        )
        assert record_usage_event(
            UsageRecord(
                ts=2000.0,
                session_id="sess-2",
                provider="deepseek",
                model="deepseek-flash",
                input_tokens=2000,
                output_tokens=500,
                cache_read_tokens=1000,
                cost_usd=0.000903,
            ),
            db=db,
        )

        sess1 = get_session_usage_summary("sess-1", db=db)
        assert sess1.event_count == 2
        assert sess1.total_input_tokens == 1500
        assert sess1.total_output_tokens == 300
        assert sess1.total_cache_read_tokens == 400
        assert sess1.total_cost_usd == pytest.approx(0.00393)

        overall = get_usage_summary(since_ts=1005.0, db=db)
        assert overall.event_count == 2
        assert overall.total_cost_usd == pytest.approx(0.002403)

        by_model = get_usage_by_model(db=db)
        assert [row.model for row in by_model] == ["gemini-4-hydrogen", "deepseek-flash"]
        assert by_model[0].total_cost_usd == pytest.approx(0.00393)
    finally:
        db.close()


def test_missing_session_returns_zero_summary(tmp_path: Path) -> None:
    db = QuartzDB(tmp_path / "quartz.db")
    try:
        summary = get_session_usage_summary("nonexistent", db=db)
        assert summary.event_count == 0
        assert summary.total_cost_usd == 0.0
    finally:
        db.close()


def test_record_usage_event_handles_closed_db_gracefully(tmp_path: Path) -> None:
    db = QuartzDB(tmp_path / "quartz.db")
    db.close()
    # Best-effort persistence must not crash a turn if DB fails
    ok = record_usage_event(
        UsageRecord(
            ts=1000.0,
            session_id="sess-1",
            provider="google",
            model="gemini-4-hydrogen",
            input_tokens=100,
            output_tokens=10,
            cost_usd=0.001,
        ),
        db=db,
    )
    assert ok is False


def test_repeated_record_usage_event_calls_accumulate_accurately(tmp_path: Path) -> None:
    db = QuartzDB(tmp_path / "quartz.db")
    try:
        rec = UsageRecord(
            ts=1500.0,
            session_id="sess-repeat",
            provider="google",
            model="gemini-4-hydrogen",
            input_tokens=100,
            output_tokens=25,
            cache_read_tokens=50,
            cost_usd=0.001,
        )
        for _ in range(5):
            assert record_usage_event(rec, db=db) is True

        summary = get_session_usage_summary("sess-repeat", db=db)
        assert summary.event_count == 5
        assert summary.total_input_tokens == 500
        assert summary.total_output_tokens == 125
        assert summary.total_cache_read_tokens == 250
        assert summary.total_cost_usd == pytest.approx(0.005)
    finally:
        db.close()


def test_record_usage_event_warns_once_and_increments_failure_counter(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    reset_usage_record_failure_count()
    db = QuartzDB(tmp_path / "quartz.db")
    db.close()
    rec = UsageRecord(
        ts=1000.0,
        session_id="sess-fail",
        provider="google",
        model="gemini-4-hydrogen",
        input_tokens=100,
        output_tokens=10,
        cost_usd=0.001,
    )
    try:
        with caplog.at_level(logging.DEBUG, logger="quartz.storage.usage"):
            assert record_usage_event(rec, db=db) is False
            assert get_usage_record_failure_count() == 1
            assert record_usage_event(rec, db=db) is False
            assert record_usage_event(rec, db=db) is False
            assert get_usage_record_failure_count() == 3

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        debugs = [r for r in caplog.records if r.levelno == logging.DEBUG]
        assert len(warnings) == 1
        assert "gemini-4-hydrogen" in warnings[0].getMessage()
        assert len(debugs) == 2
    finally:
        reset_usage_record_failure_count()


def test_usage_queries_use_covering_indexes(tmp_path: Path) -> None:
    db = QuartzDB(tmp_path / "quartz.db")
    try:
        conn = db.read_connection()

        def _plan(sql: str, params: tuple[object, ...] = ()) -> list[str]:
            return [str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]

        session_plan = _plan(
            """
            SELECT
                COALESCE(SUM(cost_usd), 0.0),
                COALESCE(SUM(input_tokens), 0),
                COALESCE(SUM(output_tokens), 0),
                COALESCE(SUM(cache_read_tokens), 0),
                COUNT(*)
            FROM usage_events
            WHERE session_id = ?
            """,
            ("sess-1",),
        )
        assert any("USING COVERING INDEX idx_usage_events_session_cover" in line for line in session_plan), session_plan

        global_all_plan = _plan(
            """
            SELECT
                COALESCE(SUM(cost_usd), 0.0),
                COALESCE(SUM(input_tokens), 0),
                COALESCE(SUM(output_tokens), 0),
                COALESCE(SUM(cache_read_tokens), 0),
                COUNT(*)
            FROM usage_events
            """
        )
        assert any("USING COVERING INDEX" in line for line in global_all_plan), global_all_plan

        global_since_plan = _plan(
            """
            SELECT
                COALESCE(SUM(cost_usd), 0.0),
                COALESCE(SUM(input_tokens), 0),
                COALESCE(SUM(output_tokens), 0),
                COALESCE(SUM(cache_read_tokens), 0),
                COUNT(*)
            FROM usage_events
            WHERE ts >= ?
            """,
            (1000.0,),
        )
        assert any("USING COVERING INDEX idx_usage_events_ts_cover" in line for line in global_since_plan), (
            global_since_plan
        )

        by_model_all_plan = _plan(
            """
            SELECT
                provider,
                model,
                COALESCE(SUM(cost_usd), 0.0) AS total_cost,
                COALESCE(SUM(input_tokens), 0),
                COALESCE(SUM(output_tokens), 0),
                COALESCE(SUM(cache_read_tokens), 0),
                COUNT(*)
            FROM usage_events
            GROUP BY provider, model
            ORDER BY total_cost DESC, model ASC
            """
        )
        assert any(
            "USING COVERING INDEX idx_usage_events_provider_model_cover" in line for line in by_model_all_plan
        ), by_model_all_plan
        assert not any("TEMP B-TREE FOR GROUP BY" in line for line in by_model_all_plan), by_model_all_plan

        by_model_since_plan = _plan(
            """
            SELECT
                provider,
                model,
                COALESCE(SUM(cost_usd), 0.0) AS total_cost,
                COALESCE(SUM(input_tokens), 0),
                COALESCE(SUM(output_tokens), 0),
                COALESCE(SUM(cache_read_tokens), 0),
                COUNT(*)
            FROM usage_events
            WHERE ts >= ?
            GROUP BY provider, model
            ORDER BY total_cost DESC, model ASC
            """,
            (1000.0,),
        )
        assert any(
            "USING COVERING INDEX idx_usage_events_provider_model_cover" in line for line in by_model_since_plan
        ), by_model_since_plan
        assert not any("TEMP B-TREE FOR GROUP BY" in line for line in by_model_since_plan), by_model_since_plan

        global_window_plan = _plan(
            """
            SELECT
                COALESCE(SUM(cost_usd), 0.0),
                COALESCE(SUM(input_tokens), 0),
                COALESCE(SUM(output_tokens), 0),
                COALESCE(SUM(cache_read_tokens), 0),
                COUNT(*)
            FROM usage_events
            WHERE ts >= ? AND ts < ?
            """,
            (1000.0, 2000.0),
        )
        assert any("USING COVERING INDEX idx_usage_events_ts_cover" in line for line in global_window_plan), (
            global_window_plan
        )
    finally:
        db.close()


def test_get_session_usage_by_model_groups_multiple_providers_and_orders_by_cost(tmp_path: Path) -> None:
    db = QuartzDB(tmp_path / "quartz.db")
    try:
        # Session A: two models from two providers + a tie on cost to test model ASC tie-break.
        records = [
            UsageRecord(
                ts=1000.0,
                session_id="sess-a",
                provider="google",
                model="gemini-4-hydrogen",
                input_tokens=1000,
                output_tokens=200,
                cache_read_tokens=400,
                cost_usd=0.005,
            ),
            UsageRecord(
                ts=1010.0,
                session_id="sess-a",
                provider="google",
                model="gemini-4-hydrogen",
                input_tokens=500,
                output_tokens=100,
                cache_read_tokens=200,
                cost_usd=0.005,
            ),
            UsageRecord(
                ts=1020.0,
                session_id="sess-a",
                provider="deepseek",
                model="deepseek-flash",
                input_tokens=2000,
                output_tokens=400,
                cache_read_tokens=1000,
                cost_usd=0.002,
            ),
            UsageRecord(
                ts=1030.0,
                session_id="sess-a",
                provider="anthropic",
                model="claude-haiku-4",
                input_tokens=800,
                output_tokens=100,
                cache_read_tokens=0,
                cost_usd=0.002,
            ),
            # Session B: must not leak into Session A results.
            UsageRecord(
                ts=1040.0,
                session_id="sess-b",
                provider="openai",
                model="gpt-5",
                input_tokens=5000,
                output_tokens=1000,
                cache_read_tokens=0,
                cost_usd=0.50,
            ),
        ]
        for rec in records:
            assert record_usage_event(rec, db=db)

        rows = get_session_usage_by_model("sess-a", db=db)
        assert [(r.provider, r.model) for r in rows] == [
            ("google", "gemini-4-hydrogen"),
            ("anthropic", "claude-haiku-4"),
            ("deepseek", "deepseek-flash"),
        ]
        assert rows[0].event_count == 2
        assert rows[0].total_input_tokens == 1500
        assert rows[0].total_output_tokens == 300
        assert rows[0].total_cache_read_tokens == 600
        assert rows[0].total_cost_usd == pytest.approx(0.010)

        assert get_session_usage_by_model("sess-missing", db=db) == []
    finally:
        db.close()


def test_usage_summary_until_ts_window_for_period_over_period_delta(tmp_path: Path) -> None:
    db = QuartzDB(tmp_path / "quartz.db")
    try:
        # Prior window: [1000, 2000), Current window: [2000, 3000)
        events = [
            # Before prior window (excluded)
            UsageRecord(ts=999.0, session_id="s0", provider="google", model="gemini-4-hydrogen", cost_usd=1.0),
            # Prior window: ts == 1000.0 included, ts == 1500.0 included
            UsageRecord(
                ts=1000.0,
                session_id="s1",
                provider="google",
                model="gemini-4-hydrogen",
                input_tokens=1000,
                output_tokens=100,
                cache_read_tokens=250,
                cost_usd=0.010,
            ),
            UsageRecord(
                ts=1500.0,
                session_id="s1",
                provider="deepseek",
                model="deepseek-flash",
                input_tokens=2000,
                output_tokens=200,
                cache_read_tokens=1000,
                cost_usd=0.005,
            ),
            # Current window boundary: ts == 2000.0 excluded from prior (half-open), included in current
            UsageRecord(
                ts=2000.0,
                session_id="s2",
                provider="google",
                model="gemini-4-hydrogen",
                input_tokens=4000,
                output_tokens=500,
                cache_read_tokens=2000,
                cost_usd=0.030,
            ),
        ]
        for rec in events:
            assert record_usage_event(rec, db=db)

        prior = get_usage_summary(since_ts=1000.0, until_ts=2000.0, db=db)
        assert prior.event_count == 2
        assert prior.total_cost_usd == pytest.approx(0.015)
        assert prior.total_input_tokens == 3000
        assert prior.total_output_tokens == 300
        assert prior.total_cache_read_tokens == 1250

        current = get_usage_summary(since_ts=2000.0, until_ts=3000.0, db=db)
        assert current.event_count == 1
        assert current.total_cost_usd == pytest.approx(0.030)

        before_2000 = get_usage_summary(until_ts=2000.0, db=db)
        assert before_2000.event_count == 3
        assert before_2000.total_cost_usd == pytest.approx(1.015)

        prior_models = get_usage_by_model(since_ts=1000.0, until_ts=2000.0, db=db)
        assert [(r.provider, r.model) for r in prior_models] == [
            ("google", "gemini-4-hydrogen"),
            ("deepseek", "deepseek-flash"),
        ]
    finally:
        db.close()
