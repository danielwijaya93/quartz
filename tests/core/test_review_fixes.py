"""Targeted unit tests for core, provider, storage, and bootstrap review fixes."""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx2
import pytest

from quartz.core.background import query_running_bash
from quartz.core.commands.model_cmds import apply_model_switch
from quartz.core.commands.settings_cmds import cmd_settings
from quartz.core.compact import _is_tool_images_msg
from quartz.core.loop import (
    SteeringQueue,
    TurnAborted,
    _call_model_once,
    _is_transient_provider_error,
)
from quartz.core.pricing import lookup_pricing
from quartz.core.session import Session
from quartz.core.session_naming import format_osc7501_session
from quartz.core.turn import TurnStatus, TurnView, run_interactive_turn
from quartz.errors import ProviderError
from quartz.kernel.session_index_parser import _Scanner
from quartz.providers.base import ReasoningDetailsAccumulator, _parse_sse_frame
from quartz.providers.http_pool import close_shared_async_http_clients, get_shared_async_http_client
from quartz.providers.openai import ModelDetails, OpenAIProvider
from quartz.providers.registry import _MODEL_DETAILS_CACHE, clear_models_cache, discover_models
from quartz.settings import Settings, load_settings, save_settings
from quartz.storage.db import QuartzDB
from quartz.storage.migrations import CURRENT_SCHEMA_VERSION


class TestTransientRetries:
    def test_provider_error_wrapping_httpx2_transport_error_is_transient(self) -> None:
        cause = httpx2.ConnectError("boom")
        try:
            raise ProviderError("failed") from cause
        except ProviderError as exc:
            assert _is_transient_provider_error(exc) is True

    def test_provider_error_wrapping_httpx2_timeout_is_transient(self) -> None:
        cause = httpx2.ReadTimeout("timed out")
        try:
            raise ProviderError("failed") from cause
        except ProviderError as exc:
            assert _is_transient_provider_error(exc) is True

    def test_provider_error_wrapping_value_error_is_not_transient(self) -> None:
        try:
            raise ProviderError("bad request") from ValueError("bad")
        except ProviderError as exc:
            assert _is_transient_provider_error(exc) is False


class TestProvidersFixes:
    def test_video_as_file_only_downgrades_when_body_has_video_url(self) -> None:
        provider = OpenAIProvider(api_key="k", base_url="https://example.test/v1")
        body_no_video = {"messages": [{"role": "user", "content": "hi"}]}
        assert provider._maybe_downgrade_capabilities(400, "video_url unsupported", body_no_video) is False
        assert provider.capabilities.video_as_file is False

        body_with_video = {
            "messages": [{"role": "user", "content": [{"type": "video_url", "video_url": {"url": "x"}}]}]
        }
        assert provider._maybe_downgrade_capabilities(400, "video_url unsupported", body_with_video) is True
        assert provider.capabilities.video_as_file is True

    def test_parse_sse_frame_checks_error_even_with_choices(self) -> None:
        frame = [json.dumps({"choices": [], "error": {"code": 429, "message": "rate limited"}})]
        with pytest.raises(ProviderError) as exc_info:
            _parse_sse_frame(frame, provider="test")
        assert exc_info.value.status_code == 429

        null_err = [json.dumps({"choices": [], "error": None})]
        parsed = _parse_sse_frame(null_err, provider="test")
        assert parsed is not None and parsed["error"] is None

    def test_reasoning_details_accumulator_merges_without_mutation(self) -> None:
        acc = ReasoningDetailsAccumulator()
        acc.extend([{"type": "reasoning.text", "index": 0, "text": "a"}])
        acc.extend([{"type": "reasoning.text", "index": 0, "text": "b"}])
        acc.extend([{"type": "reasoning.text", "index": 0, "text": "c"}])
        built = acc.build()
        assert built == [{"type": "reasoning.text", "index": 0, "text": "abc"}]

    def test_http_pool_weakkey_and_close_current_loop(self) -> None:
        async def _run() -> None:
            c1 = get_shared_async_http_client(timeout=5.0)
            c2 = get_shared_async_http_client(timeout=5.0)
            assert c1 is c2
            await close_shared_async_http_clients()
            assert c1.is_closed

        asyncio.run(_run())

    def test_discover_models_populates_details_cache_with_explicit_client(self) -> None:
        clear_models_cache()

        class FakeClient:
            base_url = "https://api.deepseek.com/v1/"

            def list_model_details(self) -> list[ModelDetails]:
                return [ModelDetails(id="deepseek-chat", context_length=65536)]

            def list_models(self) -> list[str]:
                raise AssertionError("should not fall back when list_model_details returned a list")

        models, err = discover_models("deepseek", client=FakeClient(), use_cache=True)  # type: ignore[arg-type]
        assert err is None
        assert models == ["deepseek-chat"]
        assert ("deepseek", "https://api.deepseek.com/v1") in _MODEL_DETAILS_CACHE
        clear_models_cache()


class TestCoreLoopAndCompactFixes:
    def test_is_tool_images_msg_recognizes_tool_media(self) -> None:
        assert _is_tool_images_msg({"role": "user", "content": [{"type": "text", "text": "[tool-images] x"}]})
        assert _is_tool_images_msg({"role": "user", "content": [{"type": "text", "text": "[tool-media] x"}]})
        assert not _is_tool_images_msg({"role": "user", "content": [{"type": "text", "text": "hello"}]})

    def test_steering_queue_ignores_blank_entries(self) -> None:
        q = SteeringQueue()
        q.put_nowait("")
        q.put_nowait("   \n\t  ")
        assert q.empty()
        q.put_nowait("real steer")
        assert not q.empty()
        assert q.get_nowait() == "real steer"

    def test_call_model_once_aborts_during_complete(self) -> None:
        abort = asyncio.Event()

        class SlowClient:
            async def complete(self, **_: Any) -> Any:
                await asyncio.sleep(5.0)
                raise AssertionError("should have been cancelled")

        async def _run() -> None:
            task = asyncio.create_task(
                _call_model_once(
                    SlowClient(),  # type: ignore[arg-type]
                    "m",
                    [],
                    tools=[],
                    stream=False,
                    abort_event=abort,
                )
            )
            await asyncio.sleep(0.02)
            abort.set()
            with pytest.raises(TurnAborted):
                await task

        asyncio.run(_run())


class TestCommandsAndCoreFixes:
    def test_apply_model_switch_calls_aclose_on_old_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        closed: list[str] = []

        class OldClient:
            async def aclose(self) -> None:
                closed.append("aclosed")

        class NewClient:
            pass

        monkeypatch.setattr(
            "quartz.providers.selection.build_provider",
            lambda **_: (NewClient(), "deepseek", "deepseek-chat", "medium"),
        )

        class FakeRT:
            client: Any = OldClient()
            provider_name = "deepseek"
            model = "old"
            effort = "low"
            max_context_tokens = 128_000
            active_session = None

        ok, _ = apply_model_switch(FakeRT(), "deepseek", "deepseek-chat", "medium")  # type: ignore[arg-type]
        assert ok is True
        assert closed == ["aclosed"]

    def test_cmd_settings_does_not_persist_runtime_overrides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_path = tmp_path / "config.json"
        monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(cfg_path))
        save_settings(Settings(compact_reserve_tokens=16_384, progress_every=4, theme="default"))

        class FakeRT:
            compact_reserve_tokens = 99_999  # temporary CLI override
            keep_recent_tokens = 32_000
            progress_every = 4
            notifications = True
            provider_name = "deepseek"
            model = "deepseek-chat"
            effort = "medium"

        res = cmd_settings(FakeRT(), "theme nord")  # type: ignore[arg-type]
        assert res is not None and res.kind == "text"
        loaded = load_settings()
        assert loaded.theme == "nord"
        assert loaded.compact_reserve_tokens == 16_384

    def test_pricing_refuses_unlisted_tier_suffixes_and_has_mini_tiers(self) -> None:
        assert lookup_pricing("gpt-4o-mini") is not None
        assert lookup_pricing("gpt-4o-mini") != lookup_pricing("gpt-4o")
        assert lookup_pricing("gpt-4.1-nano") is not None
        assert lookup_pricing("gpt-4.1-nano") != lookup_pricing("gpt-4.1")
        assert lookup_pricing("gpt-5-mini") is not None
        assert lookup_pricing("gpt-5-mini") != lookup_pricing("gpt-5")
        assert lookup_pricing("o3-mini") is not None
        assert lookup_pricing("o3-mini") != lookup_pricing("o3")
        assert lookup_pricing("gpt-4o-micro") is None
        assert lookup_pricing("gpt-4.1-2025-04-14") == lookup_pricing("gpt-4.1")

    def test_osc7501_truncates_utf8_on_char_boundary(self) -> None:
        title = "é" * 200
        seq = format_osc7501_session("sid-1", title=title)
        b64 = seq.split("title_b64=", 1)[1].split("\x1b\\", 1)[0]
        decoded = base64.b64decode(b64).decode("utf-8")
        assert decoded.encode("utf-8")
        assert len(decoded.encode("utf-8")) <= 192

    def test_scanner_absorb_patch_ignores_non_dict_patch_in_tail(self) -> None:
        scanner = _Scanner(tail=True)
        scanner.absorb_patch({"type": "meta_patch", "patch": ["not", "a", "dict"]})
        assert scanner.meta_patches == {}

    def test_recorded_cwd_reads_only_first_meta_line(self, tmp_path: Path) -> None:
        session = Session.create(tmp_path, sessions_dir=tmp_path)
        session.save_messages([{"role": "user", "content": "hi"}])
        assert Session.recorded_cwd(session.id, sessions_dir=tmp_path) == str(tmp_path.resolve())

    def test_query_running_bash_calls_jobs_once(self) -> None:
        calls = {"jobs": 0, "count": 0}

        class FakeKernel:
            def running_bash_jobs(self) -> list[dict[str, Any]]:
                calls["jobs"] += 1
                return [{"pid": 1}]

            def running_bash_count(self) -> int:
                calls["count"] += 1
                return 1

        class FakeRT:
            kernel = FakeKernel()

        count, jobs = query_running_bash(FakeRT())  # type: ignore[arg-type]
        assert count == 1 and len(jobs) == 1
        assert calls == {"jobs": 1, "count": 0}

    def test_turn_rollback_restores_prompt_tokens(self, tmp_path: Path) -> None:
        from quartz.core.pricing import TurnUsage

        class FakeRT:
            def __init__(self) -> None:
                self.messages: list[dict[str, Any]] = []
                self.active_session = Session.create(tmp_path, sessions_dir=tmp_path)
                self.usage_stats = TurnUsage(prompt_tokens=1234)
                self.client = object()
                self.provider_name = "p"
                self.model = "m"
                self.effort = "low"
                self.system_prompt = "sys"
                self.kernel = object()
                self.max_context_tokens = 128_000
                self.compact_reserve_tokens = 16_000
                self.keep_recent_tokens = 16_000
                self.progress_every = 0
                self.total_elapsed_s = 0.0
                self.turn_count = 0

            def persist(self) -> None:
                pass

        async def _boom(*_: Any, usage_stats: TurnUsage, **__: Any) -> Any:
            usage_stats.prompt_tokens = 9999
            raise RuntimeError("boom")

        rt = FakeRT()
        outcome = asyncio.run(run_interactive_turn(rt, TurnView(), loop_fn=_boom))  # type: ignore[arg-type]
        assert outcome.status is TurnStatus.ERROR
        assert rt.usage_stats.prompt_tokens == 1234


class TestStorageV13:
    def test_v13_migration_schema_and_covering_indexes(self, tmp_path: Path) -> None:
        db_path = tmp_path / "v13.db"
        with QuartzDB(db_path) as db:
            assert db.schema_version == CURRENT_SCHEMA_VERSION >= 13
            conn = db.read_connection()
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
            for dropped in (
                "idx_sessions_updated",
                "idx_sessions_cwd_updated",
                "idx_sessions_cwd_name_updated",
                "idx_usage_events_session_ts",
            ):
                assert dropped not in indexes
            session_cover = [r[2] for r in conn.execute("PRAGMA index_info(idx_usage_events_session_cover)").fetchall()]
            ts_cover = [r[2] for r in conn.execute("PRAGMA index_info(idx_usage_events_ts_cover)").fetchall()]
            assert "provider" in session_cover and "model" in session_cover
            assert "provider" in ts_cover and "model" in ts_cover

    def test_close_does_not_fail_on_other_thread_conn(self, tmp_path: Path) -> None:
        db = QuartzDB(tmp_path / "t.db")
        assert isinstance(db.read_connection(), sqlite3.Connection)
        db.close()
        assert db.closed
