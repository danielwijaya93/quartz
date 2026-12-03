"""Regression tests for web session-switching and model-selector latency optimizations."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from quartz.bootstrap import BootstrapOptions, build_runtime
from quartz.core.commands.model_cmds import apply_model_switch
from quartz.providers import registry as reg
from quartz.web.context import AppContext
from quartz.web.routes.settings import create_router as create_settings_router
from quartz.web.session import SessionManager


def test_discover_models_single_pass_populates_effort_cache_and_closes_client(monkeypatch: Any) -> None:
    """OpenAI-compatible discovery uses list_model_details once to populate both caches."""
    reg.clear_models_cache()
    reg.clear_effort_cache()
    calls = {"details": 0, "list": 0, "closed": 0}

    class FakeOpenAIProvider:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def list_model_details(self) -> list[Any]:
            calls["details"] += 1
            return [
                SimpleNamespace(id="gpt-test-b", supported_efforts=["low", "high"], default_effort="high"),
                SimpleNamespace(id="gpt-test-a", supported_efforts=["low", "medium"], default_effort="medium"),
            ]

        def list_models(self) -> list[str]:
            calls["list"] += 1
            return ["gpt-test-a", "gpt-test-b"]

        def close(self) -> None:
            calls["closed"] += 1

    monkeypatch.setattr(reg, "resolve_provider_credentials", lambda _p: ("sk-test", "https://api.example/v1", None))
    monkeypatch.setattr("quartz.providers.openai.OpenAIProvider", FakeOpenAIProvider)

    models, err = reg.discover_models("openai", use_cache=True)
    assert err is None
    assert models == ["gpt-test-a", "gpt-test-b"]
    assert calls["details"] == 1
    assert calls["list"] == 0
    assert calls["closed"] == 1

    # Subsequent effort lookups hit cache without another HTTP request.
    assert reg.discovered_efforts("openai", "gpt-test-b") == ["low", "high"]
    assert reg.discovered_efforts("openai", "gpt-test-a") == ["low", "medium"]
    assert calls["details"] == 1
    reg.clear_models_cache()
    reg.clear_effort_cache()


def test_apply_model_switch_does_not_block_on_network_context_lookup(monkeypatch: Any) -> None:
    """Model switch resolves offline context tokens immediately and refreshes in background."""
    block = threading.Event()
    refresh_started = threading.Event()

    class SlowDetailsClient:
        def list_model_details(self) -> list[dict[str, Any]]:
            refresh_started.set()
            block.wait(timeout=2.0)
            return [{"id": "gpt-5", "context_length": 256_000}]

    rt = SimpleNamespace(
        client=None,
        provider_name="google",
        model="gemini-2.5-pro",
        effort="medium",
        max_context_tokens=128_000,
    )

    monkeypatch.setattr(
        "quartz.providers.selection.build_provider",
        lambda **_kw: (SlowDetailsClient(), "openai", "gpt-5", "high"),
    )
    monkeypatch.setattr("quartz.providers.registry.save_model_config", lambda *_a: None)

    ok, msg = apply_model_switch(rt, "openai", "gpt-5", "high")  # type: ignore[arg-type]
    assert ok is True
    assert "gpt-5" in msg
    assert rt.model == "gpt-5"
    assert rt.effort == "high"
    # Returned immediately without waiting for `block`!
    assert refresh_started.wait(timeout=1.0)
    block.set()


def test_select_model_emits_compact_session_meta_instead_of_full_snapshot(tmp_path: Path, monkeypatch: Any) -> None:
    """POST /api/models/select emits session_meta rather than full session_state transcript."""
    emitted: list[dict[str, Any]] = []
    fake_rt = SimpleNamespace(
        provider_name="openai",
        model="gpt-5",
        effort="high",
        max_context_tokens=200_000,
        active_session=SimpleNamespace(id="sess-1"),
        usage_stats=SimpleNamespace(context_pct=lambda _m: 12.5),
    )
    fake_ws = SimpleNamespace(
        built=True,
        runtime=fake_rt,
        emit=lambda frame: emitted.append(frame),
        asnapshot=MagicMock(side_effect=AssertionError("asnapshot should not be called on model switch")),
    )
    manager = MagicMock(spec=SessionManager)
    manager.cwd = tmp_path
    manager.get_session.return_value = fake_ws
    manager.current_session = fake_ws

    app = FastAPI()
    ctx = AppContext(
        manager=manager,
        sidebar=MagicMock(),
        push_store=MagicMock(),
        file_registry=MagicMock(),
        static_dir=None,
        dev=False,
        auth_token=None,
    )
    app.include_router(create_settings_router(ctx))
    monkeypatch.setattr(
        "quartz.core.commands.apply_model_switch",
        lambda _rt, _p, _m, _e: (True, "Switched to openai / gpt-5 (effort: high)."),
    )

    client = TestClient(app)
    resp = client.post(
        "/api/models/select",
        json={"provider": "openai", "model": "gpt-5", "effort": "high", "sessionId": "sess-1"},
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert emitted == [
        {
            "type": "session_meta",
            "sessionId": "sess-1",
            "model": "gpt-5",
            "effort": "high",
            "maxContextTokens": 200_000,
            "contextPct": 12.5,
        }
    ]


def test_lazy_provider_resolves_selection_offline_without_building_client(tmp_path: Path, monkeypatch: Any) -> None:
    """BootstrapOptions(lazy_provider=True) populates provider/model/effort offline."""
    monkeypatch.setattr(
        "quartz.bootstrap.resolve_provider_selection",
        lambda **_kw: ("google", "gemini-2.5-pro", "high"),
    )
    with patch("quartz.bootstrap.build_provider", side_effect=AssertionError("should not build eagerly")):
        rt, resumed = build_runtime(
            BootstrapOptions(
                cwd=tmp_path,
                lazy_provider=True,
                lazy_kernel=True,
                origin="web",
                transport="web",
            )
        )
    try:
        assert resumed is False
        assert rt.provider_name == "google"
        assert rt.model == "gemini-2.5-pro"
        assert rt.effort == "high"
    finally:
        rt.kernel.close()


def test_ws_load_session_supersedes_stale_inflight_load(tmp_path: Path) -> None:
    """Clicking session B while session A is still loading cancels A and only pushes B."""
    from quartz.web.routes.ws import _ConnState, _DispatchContext, _handle_load_session
    from quartz.web.schemas import LoadSessionFrame

    pushed: list[dict[str, Any]] = []
    started_a = asyncio.Event()
    release_a = asyncio.Event()

    def _make_session(sid: str) -> Any:
        ws = SimpleNamespace(
            built=True,
            turn_running=False,
            turn_id=None,
            turn_status=None,
            runtime=SimpleNamespace(active_session=SimpleNamespace(id=sid, rich_ui=False)),
            attach=lambda _p: None,
            detach=lambda _p: None,
            set_system_prompt_append=lambda _a: None,
        )

        async def _asnapshot(*, settings: Any = None) -> dict[str, Any]:
            return {"type": "session_state", "sessionId": sid, "turnRunning": False}

        ws.asnapshot = _asnapshot
        return ws

    sess_a = _make_session("sess-a")
    sess_b = _make_session("sess-b")

    async def _aget_or_load(sid: str) -> Any:
        if sid == "sess-a":
            started_a.set()
            await release_a.wait()
            return sess_a
        return sess_b

    manager = SimpleNamespace(
        aget_or_load_session=_aget_or_load,
        rich_ui_prompt="",
        cache_rich_ui_prompt=lambda _p: None,
        watcher=SimpleNamespace(state_payload=lambda _sid: {"mode": "off"}),
        active_sessions_items=list,
    )
    app = SimpleNamespace(state=SimpleNamespace(session=None))
    conn = _ConnState()
    ctx = _DispatchContext(
        manager=manager,  # type: ignore[arg-type]
        conn=conn,
        app=app,  # type: ignore[arg-type]
        push=pushed.append,
        sidebar=MagicMock(),
    )

    async def _run() -> None:
        await _handle_load_session(ctx, LoadSessionFrame(type="load_session", sessionId="sess-a"))
        await started_a.wait()
        await _handle_load_session(ctx, LoadSessionFrame(type="load_session", sessionId="sess-b"))
        release_a.set()
        if conn.load_task is not None:
            await conn.load_task

    asyncio.run(_run())
    session_states = [f["sessionId"] for f in pushed if f.get("type") == "session_state"]
    assert session_states == ["sess-b"]
