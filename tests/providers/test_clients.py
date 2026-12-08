"""Provider HTTP clients: OpenAI-compatible, effort discovery, pooling, OpenCode, Antigravity.

Merged from `test_openai_client.py`, `test_effort_discovery.py`, `test_http_pool.py`, `test_opencode_go.py`, `test_google_antigravity.py`.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import json
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx2
import pytest

import quartz.providers.registry as models
import quartz.tui.command_modals as command_modals
from quartz.auth.google import GoogleCredentials, antigravity_user_agent
from quartz.auth.store import save_provider_auth
from quartz.errors import ContextOverflowError, ProviderError
from quartz.providers.base import TextDelta, ToolCallDelta, UsageEvent
from quartz.providers.google import (
    STATIC_ANTIGRAVITY_MODELS,
    GoogleAntigravityProvider,
    build_cloudcode_request,
    clear_antigravity_catalog_cache,
    discover_antigravity_models,
    get_max_output_tokens,
    get_model_enum,
    get_thinking_config,
    resolve_antigravity_runtime,
)
from quartz.providers.http_pool import (
    close_shared_async_http_clients,
    get_shared_async_http_client,
)
from quartz.providers.openai import ModelDetails, OpenAIProvider, parse_model_detail, parse_model_details
from quartz.providers.registry import (
    PROVIDERS,
    discover_models,
    provider_request_headers,
    resolve_context_tokens,
)

# --- from test_openai_client.py ---

class _FakeStreamResp:
    def __init__(
        self,
        status_code: int,
        lines: list[str] | None = None,
        body: bytes = b"",
        *,
        read_error: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self._lines = lines or []
        self._body = body
        self._read_error = read_error
        self.enter_count = 0
        self.exit_count = 0

    async def __aenter__(self) -> _FakeStreamResp:
        self.enter_count += 1
        return self

    async def __aexit__(self, *args: Any) -> bool:
        self.exit_count += 1
        return False

    async def aread(self) -> bytes:
        if self._read_error is not None:
            raise self._read_error
        return self._body

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._lines:
            yield line


class _FakePostResp:
    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> Any:
        return self._payload


class _FakeAsyncHttp:
    def __init__(self, stream_resp: _FakeStreamResp | None = None, post_resp: _FakePostResp | None = None) -> None:
        self._stream_resp = stream_resp
        self._post_resp = post_resp

    def stream(self, *args: Any, **kwargs: Any) -> _FakeStreamResp:
        assert self._stream_resp is not None
        return self._stream_resp

    async def post(self, *args: Any, **kwargs: Any) -> _FakePostResp:
        assert self._post_resp is not None
        return self._post_resp


async def test_sse_streaming_text_fragmented_tool_calls_usage_and_done() -> None:
    lines = [
        'data: {"choices": [{"delta": {"content": "Hello "}}]}',
        "",
        'data: {"choices": [{"delta": {"content": "world"}}]}',
        "",
        'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "ipython", "arguments": "{\\"co"}}]}}]}',
        "",
        'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "de\\": \\"1+1\\"}"}}]}}]}',
        "",
        'data: {"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 15, "prompt_tokens_details": {"cached_tokens": 40}}}',
        "",
        "data: [DONE]",
        "",
        'data: {"choices": [{"delta": {"content": "ignored after done"}}]}',
        "",
    ]
    fake_resp = _FakeStreamResp(200, lines=lines)

    client = OpenAIProvider(
        api_key="sk-test",
        base_url="https://example.test/v1",
        async_http_client=_FakeAsyncHttp(stream_resp=fake_resp),  # type: ignore[arg-type]
    )

    stream = await client.stream(
        model="gpt-4.1",
        messages=[{"role": "user", "content": "hi"}],
    )
    events = [ev async for ev in stream]

    assert len(events) == 5
    assert events[0] == TextDelta(text="Hello ")
    assert events[1] == TextDelta(text="world")
    assert isinstance(events[2], ToolCallDelta)
    assert events[2].id == "call_1"
    assert events[2].name == "ipython"
    assert events[2].arguments_delta == '{"co'
    assert isinstance(events[3], ToolCallDelta)
    assert events[3].arguments_delta == 'de": "1+1"}'
    assert isinstance(events[4], UsageEvent)
    assert events[4].usage.input_tokens == 120
    assert events[4].usage.output_tokens == 15
    assert events[4].usage.cached_tokens == 40
    assert fake_resp.exit_count == 1

    # Calling aclose() again is idempotent and does not double-exit ctx.
    await stream.aclose()
    assert fake_resp.exit_count == 1


async def test_sse_close_mid_stream_interrupts_live_blocking_http_server() -> None:
    first_chunk_received = asyncio.Event()
    release_server = threading.Event()

    class _BlockingSSEHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'data: {"choices": [{"delta": {"content": "first"}}]}\n\n')
            self.wfile.flush()
            release_server.wait(timeout=5.0)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _BlockingSSEHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    client = OpenAIProvider(
        api_key="sk-test",
        base_url=f"http://127.0.0.1:{port}/v1",
        timeout=5.0,
    )
    try:
        stream = await client.stream(
            model="gpt-4.1",
            messages=[{"role": "user", "content": "hi"}],
        )

        async def _abort_soon() -> None:
            await asyncio.wait_for(first_chunk_received.wait(), timeout=3.0)
            await stream.aclose()

        abort_task = asyncio.create_task(_abort_soon())

        received: list[str] = []
        with contextlib.suppress(Exception):
            # Closing the underlying socket mid-read may raise a transport error or end cleanly.
            async for event in stream:
                if isinstance(event, TextDelta):
                    received.append(event.text)
                    first_chunk_received.set()
        await abort_task
        assert received == ["first"]
    finally:
        release_server.set()
        await client.aclose()
        server.shutdown()
        server.server_close()


async def test_http_400_bad_request_vs_context_overflow() -> None:
    # 400 non-overflow -> ProviderError (streaming)
    bad_resp = _FakeStreamResp(400, body=b'{"error": {"message": "invalid parameter"}}')
    client = OpenAIProvider(
        api_key="sk-test",
        base_url="https://example.test/v1",
        async_http_client=_FakeAsyncHttp(stream_resp=bad_resp),  # type: ignore[arg-type]
    )
    with pytest.raises(ProviderError) as exc_bad:
        await client.stream(
            model="gpt-4.1",
            messages=[{"role": "user", "content": "hi"}],
        )
    assert exc_bad.value.status_code == 400
    assert not isinstance(exc_bad.value, ContextOverflowError)
    assert bad_resp.exit_count == 1

    # 400 context overflow -> ContextOverflowError (streaming)
    ovf_400 = _FakeStreamResp(
        400,
        body=b'{"error": {"message": "This model\'s maximum context length is 128000 tokens"}}',
    )
    client._async_client = _FakeAsyncHttp(stream_resp=ovf_400)  # type: ignore[assignment]
    with pytest.raises(ContextOverflowError) as exc_ovf:
        await client.stream(
            model="gpt-4.1",
            messages=[{"role": "user", "content": "hi"}],
        )
    assert exc_ovf.value.status_code == 400
    assert ovf_400.exit_count == 1

    # 413 context overflow -> ContextOverflowError (non-streaming)
    client._async_client = _FakeAsyncHttp(post_resp=_FakePostResp(413, text="prompt is too long"))  # type: ignore[assignment]
    with pytest.raises(ContextOverflowError) as exc_413:
        await client.complete(
            model="gpt-4.1",
            messages=[{"role": "user", "content": "hi"}],
        )
    assert exc_413.value.status_code == 413


async def test_stream_cleanup_when_read_raises_on_error_status() -> None:
    broken_resp = _FakeStreamResp(500, read_error=OSError("socket reset"))
    client = OpenAIProvider(
        api_key="sk-test",
        base_url="https://example.test/v1",
        async_http_client=_FakeAsyncHttp(stream_resp=broken_resp),  # type: ignore[arg-type]
    )

    with pytest.raises(OSError, match="socket reset"):
        await client.stream(
            model="gpt-4.1",
            messages=[{"role": "user", "content": "hi"}],
        )
    assert broken_resp.enter_count == 1
    assert broken_resp.exit_count == 1


async def test_non_streaming_response_parsing() -> None:
    payload = {
        "choices": [
            {
                "message": {
                    "content": "Done.",
                    "tool_calls": [
                        {
                            "id": "call_abc",
                            "type": "function",
                            "function": {
                                "name": "ipython",
                                "arguments": json.dumps({"code": "2 + 2"}),
                            },
                        }
                    ],
                }
            }
        ],
        "usage": {
            "prompt_tokens": 50,
            "completion_tokens": 10,
            "prompt_tokens_details": {"cached_tokens": 20},
        },
    }
    client = OpenAIProvider(
        api_key="sk-test",
        base_url="https://example.test/v1",
        async_http_client=_FakeAsyncHttp(post_resp=_FakePostResp(200, payload=payload)),  # type: ignore[arg-type]
    )

    resp = await client.complete(
        model="gpt-4.1",
        messages=[{"role": "user", "content": "hi"}],
    )
    assert resp.text == "Done."
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].id == "call_abc"
    assert resp.tool_calls[0].name == "ipython"
    assert json.loads(resp.tool_calls[0].arguments) == {"code": "2 + 2"}
    assert resp.usage.input_tokens == 50
    assert resp.usage.output_tokens == 10
    assert resp.usage.cached_tokens == 20


def test_models_list(monkeypatch: Any) -> None:
    class _FakeSyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _FakeSyncClient:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def get(self, *args: Any, **kwargs: Any) -> _FakePostResp:
            return _FakePostResp(
                200,
                payload={"data": [{"id": "gpt-4.1"}, {"id": "o4-mini"}, {"invalid": "skip"}]},
            )

    monkeypatch.setattr(httpx2, "Client", _FakeSyncClient)
    client = OpenAIProvider(api_key="sk-test", base_url="https://example.test/v1")

    models = client.list_models()
    assert models == ["gpt-4.1", "o4-mini"]


def test_parse_usage_deepseek_prompt_cache_hit_tokens() -> None:
    from quartz.providers.openai import _parse_usage

    # Direct DeepSeek shape: prompt_cache_hit_tokens, no prompt_tokens_details.
    usage = _parse_usage(
        {
            "prompt_tokens": 64230,
            "completion_tokens": 1188,
            "prompt_cache_hit_tokens": 64000,
            "prompt_cache_miss_tokens": 230,
        }
    )
    assert usage is not None
    assert usage.input_tokens == 64230
    assert usage.cached_tokens == 64000
    assert usage.output_tokens == 1188


def test_parse_usage_openai_shape_still_preferred() -> None:
    from quartz.providers.openai import _parse_usage

    usage = _parse_usage(
        {
            "prompt_tokens": 100,
            "completion_tokens": 25,
            "prompt_tokens_details": {"cached_tokens": 40},
        }
    )
    assert usage is not None
    assert usage.cached_tokens == 40

    # No cache fields at all -> 0, and non-dict usage -> None.
    assert _parse_usage({"prompt_tokens": 10}).cached_tokens == 0  # type: ignore[union-attr]
    assert _parse_usage(None) is None
    assert _parse_usage("nope") is None


# --- from test_effort_discovery.py ---

@pytest.fixture(autouse=True)
def _enable_effort_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Discovery tests must run enabled regardless of outer CI/env settings."""
    monkeypatch.setenv("QUARTZ_EFFORT_DISCOVERY", "1")
    models.clear_effort_cache()
OPENROUTER_ITEM = {
    "id": "meta/muse-ember",
    "reasoning": {
        "mandatory": True,
        "supported_efforts": ["max", "xhigh", "high", "medium", "low", "minimal"],
        "default_effort": "max",
    },
    "supported_parameters": [
        "include_reasoning",
        "max_tokens",
        "reasoning",
        "reasoning_effort",
        "tools",
    ],
}
DEEPSEEK_ITEM = {
    "id": "deepseek-flash",
    "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"},
}
OPENCODE_GO_ITEM = {
    "id": "glm-5.3",
    "type": "chat",
    "capabilities": {
        "tools": {"supported": True},
        "reasoning": {"supported": True, "effort": ["low", "high", "max"]},
        "structured_output": True,
    },
    "limit": {"context": 1_000_000, "output": 131_072},
}


def test_parse_openrouter_shape() -> None:
    details = parse_model_detail(OPENROUTER_ITEM)
    assert details == ModelDetails(
        id="meta/muse-ember",
        supported_efforts=["max", "xhigh", "high", "medium", "low", "minimal"],
        default_effort="max",
        reasoning_param_supported=True,
        reasoning_effort_param_supported=True,
    )


def test_parse_deepseek_shape() -> None:
    details = parse_model_detail(DEEPSEEK_ITEM)
    assert details is not None
    assert details.id == "deepseek-flash"
    assert details.supported_efforts == ["low", "high", "max"]
    assert details.default_effort == "high"
    # DeepSeek does not advertise supported_parameters -> unknown, not False.
    assert details.reasoning_param_supported is None


def test_parse_unknown_and_malformed_shapes() -> None:
    plain = parse_model_detail({"id": "openai/gpt-4.1"})
    assert plain is not None
    assert plain.supported_efforts is None
    assert plain.default_effort is None
    assert parse_model_detail({"id": ""}) is None
    assert parse_model_detail({}) is None
    assert parse_model_detail("nope") is None
    assert parse_model_detail({"id": "x", "reasoning": {"supported_efforts": []}}) is not None


def test_parse_opencode_go_shape() -> None:
    details = parse_model_detail(OPENCODE_GO_ITEM)
    assert details is not None
    assert details.supported_efforts == ["low", "high", "max"]
    # Go advertises no default level: callers fall back to the first level.
    assert details.default_effort is None
    assert details.context_length == 1_000_000
    # No supported_parameters list -> unknown, not False.
    assert details.reasoning_effort_param_supported is None


def test_parse_model_details_dedupes_and_skips_bad_entries() -> None:
    items: Any = [
        OPENROUTER_ITEM,
        {"id": "meta/muse-ember", "reasoning": {"supported_efforts": ["low"]}},
        {"no_id": True},
        DEEPSEEK_ITEM,
        "garbage",
    ]
    details = parse_model_details(items)
    assert [d.id for d in details] == ["meta/muse-ember", "deepseek-flash"]
    assert details[0].default_effort == "max"


async def test_list_model_details_offline_parse() -> None:
    from quartz.providers.openai import OpenAIProvider

    client = OpenAIProvider(api_key="k", base_url="https://openrouter.ai/api/v1")
    try:
        details = client.list_model_details(raw=[OPENROUTER_ITEM, DEEPSEEK_ITEM])
    finally:
        await client.aclose()
    assert [d.id for d in details] == ["meta/muse-ember", "deepseek-flash"]


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    models.clear_effort_cache()


def test_resolve_effort_prefers_discovered_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        models,
        "discover_model_efforts",
        lambda provider, model, **kw: (["max", "xhigh", "high"], "max"),
    )
    assert models.resolve_effort("openrouter", "meta/muse-ember") == "max"


def test_resolve_effort_accepts_valid_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        models,
        "discover_model_efforts",
        lambda provider, model, **kw: (["max", "xhigh", "high"], "max"),
    )
    assert models.resolve_effort("openrouter", "m", override="xhigh") == "xhigh"


def test_resolve_effort_warns_and_falls_back_on_invalid_override(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        models,
        "discover_model_efforts",
        lambda provider, model, **kw: (["max", "high"], "max"),
    )
    assert models.resolve_effort("openrouter", "m", override="ultra", override_source="--effort") == "max"
    err = capsys.readouterr().err
    assert "ultra" in err
    assert "max, high" in err


def test_resolve_effort_static_fallback_without_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(models, "discover_model_efforts", lambda provider, model, **kw: (None, None))
    # openrouter static default
    assert models.resolve_effort("openrouter", "unknown/model") == "medium"
    # explicit override still wins when nothing to validate against
    assert models.resolve_effort("openrouter", "unknown/model", override="xhigh") == "xhigh"


def test_resolve_effort_uses_first_level_when_default_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(models, "discover_model_efforts", lambda provider, model, **kw: (["low", "high"], None))
    assert models.resolve_effort("deepseek", "deepseek-flash") == "low"


def test_discover_model_efforts_caches_per_model(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class _FakeClient:
        def __init__(self, **kw: Any) -> None:
            self.kw = kw

        def list_model_details(self) -> list[ModelDetails]:
            return [ModelDetails(id="meta/muse-ember", supported_efforts=["max"], default_effort="max")]

        def close(self) -> None:
            calls.append("close")

    import quartz.providers.openai as oc

    monkeypatch.setattr(oc, "OpenAIProvider", _FakeClient)
    monkeypatch.setattr(
        models, "resolve_provider_credentials", lambda provider, path=None: ("key", "https://x/v1", "auth.json")
    )

    fetched: list[str] = []

    class _CountingClient(_FakeClient):
        def list_model_details(self) -> list[ModelDetails]:
            fetched.append("fetch")
            return super().list_model_details()

    monkeypatch.setattr(oc, "OpenAIProvider", _CountingClient)
    assert models.discover_model_efforts("openrouter", "meta/muse-ember") == (["max"], "max")
    assert models.discover_model_efforts("openrouter", "meta/muse-ember") == (["max"], "max")
    # Different model on the same provider reuses the cached /models response.
    assert models.discover_model_efforts("openrouter", "other/model") == (None, None)
    assert fetched == ["fetch"]  # cached: subsequent calls did not re-fetch


def test_discovery_respects_env_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUARTZ_EFFORT_DISCOVERY", "0")
    assert models.discover_model_efforts("openrouter", "meta/muse-ember") == (None, None)


def test_policy_efforts_prefers_discovered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        models, "discover_model_efforts", lambda provider, model, **kw: (["max", "xhigh"], "max")
    )
    assert models.policy_efforts("openrouter", "m") == ["max", "xhigh"]
    assert models.policy_efforts("openai", "gpt-4.1") == ["max", "xhigh"]


def test_model_command_picker_uses_discovered_levels(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The /model picker offers discovered levels and preselects the model default."""
    import quartz.tui.command_modals as commands
    from quartz.core.loop import TurnUsage
    from quartz.core.runtime import AgentRuntime

    monkeypatch.setattr(commands, "_provider_ready", lambda p: True)
    monkeypatch.setattr(commands, "discover_models", lambda p: (["meta/muse-ember"], None))
    monkeypatch.setattr(
        models, "discover_model_efforts", lambda provider, model, **kw: (["max", "xhigh", "high"], "max")
    )
    captured: dict[str, Any] = {}

    async def _fake_pick(title: str, options: list[tuple[str, str]], current: str | None = None) -> str:
        if title == "Provider":
            return "openrouter"
        if title.startswith("Reasoning Effort"):
            captured["options"] = options
            captured["current"] = current
            return options[0][0]
        return options[0][0]  # model

    async def _fake_searchable(title: str, options: list[tuple[str, str]], **kw: object) -> str:
        return options[0][0]

    monkeypatch.setattr(command_modals, "_pick_option", _fake_pick)
    monkeypatch.setattr(command_modals, "_pick_searchable_option", _fake_searchable)
    monkeypatch.setattr(
        commands,
        "build_provider",
        lambda **kw: (object(), "openrouter", kw["model_override"], kw["effort_override"]),
    )
    monkeypatch.setattr(commands, "save_model_config", lambda *a, **kw: None)

    rt = AgentRuntime(
        cwd=tmp_path,
        kernel=None,  # type: ignore[arg-type]
        client=None,  # type: ignore[arg-type]
        provider_name="deepseek",
        model="deepseek-flash",
        effort="high",
        system_prompt="",
        active_session=None,  # type: ignore[arg-type]
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=1000,
        compact_reserve_tokens=100,
        keep_recent_tokens=100,
        verbose=False,
        plain_output=True,
        headless=True,
    )
    # The terminal handler draws the pickers itself and reports nothing to render;
    # the assertions that matter are the captured options below.
    assert asyncio.run(commands._terminal_model(rt, "")) is None
    assert captured["options"] == [("max", "max"), ("xhigh", "xhigh"), ("high", "high")]
    assert captured["current"] == "max"


def test_build_provider_uses_discovered_effort(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    from quartz.providers import selection

    monkeypatch.setenv("QUARTZ_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setenv("QUARTZ_EFFORT_DISCOVERY", "1")
    monkeypatch.delenv("EFFORT", raising=False)
    monkeypatch.delenv("MODEL", raising=False)
    monkeypatch.setattr(models, "clear_effort_cache", lambda: None)

    from quartz.auth.store import save_provider_auth

    save_provider_auth("openrouter", "sk-or-test", "https://openrouter.ai/api/v1")
    monkeypatch.setattr(
        models, "discover_model_efforts", lambda provider, model, **kw: (["max", "xhigh"], "max")
    )
    monkeypatch.setattr(selection, "resolve_effort", lambda p, m, **kw: models.resolve_effort(p, m, **kw))

    _client, provider, _model, effort = selection.build_provider(
        provider="openrouter", model_override="meta/muse-ember"
    )
    assert provider == "openrouter"
    assert effort == "max"

    # An explicit but unsupported override falls back to the discovered default.
    _client2, _p, _m, effort2 = selection.build_provider(
        provider="openrouter", model_override="meta/muse-ember", effort_override="minimal"
    )
    assert effort2 == "max"


# --- from test_http_pool.py ---

async def test_shared_http_pool_reuses_client_and_provider_close_keeps_pool_alive() -> None:
    await close_shared_async_http_clients()
    try:
        c1 = get_shared_async_http_client(timeout=15.0)
        c2 = get_shared_async_http_client(timeout=15.0)
        assert c1 is c2

        p1 = OpenAIProvider(api_key="k1", base_url="https://example.com/v1", async_http_client=c1)
        p2 = GoogleAntigravityProvider(async_http_client=c1)
        assert p1._get_async_http() is c1
        assert p2._get_async_http() is c1

        # Closing individual providers must NOT close the shared pooled client.
        await p1.aclose()
        await p2.aclose()
        assert not getattr(c1, "is_closed", False)
        assert get_shared_async_http_client(timeout=15.0) is c1
    finally:
        await close_shared_async_http_clients()

    # After shutdown, a fresh client is created.
    c3 = get_shared_async_http_client(timeout=15.0)
    assert c3 is not c1
    await close_shared_async_http_clients()


async def test_private_provider_close_closes_owned_http_client() -> None:
    p = OpenAIProvider(api_key="k1", base_url="https://example.com/v1")
    assert p._owns_async_http is True
    client = p._get_async_http()
    await p.aclose()
    assert getattr(client, "is_closed", False) is True


# --- from test_opencode_go.py ---
SPEC = PROVIDERS["opencode-go"]


def test_spec_matches_the_documented_endpoint() -> None:
    assert SPEC.backend == "openai"
    assert SPEC.auth_type == "api_key"
    assert SPEC.base_url == "https://opencode.ai/inference/go/openai/v1"
    # Discovery-only: no preset list that could go stale or probe restricted models.
    assert SPEC.models == ()
    assert SPEC.default_model == "glm-5.3"
    assert SPEC.session_header == "x-opencode-session"


def test_offline_context_fallback_covers_the_default_model() -> None:
    assert resolve_context_tokens("opencode-go", SPEC.default_model) == 1_000_000
    # Unknown Go models fall back to the spec's window, not the 128k default.
    assert resolve_context_tokens("opencode-go", "some-new-go-model") == 1_000_000


def test_request_headers_identify_the_client_and_carry_a_session() -> None:
    headers = provider_request_headers("opencode-go")
    assert headers["User-Agent"].startswith("quartz/")
    assert headers["x-opencode-session"].startswith("quartz-")
    assert provider_request_headers("opencode-go")["x-opencode-session"] != headers["x-opencode-session"]


def test_other_providers_get_no_extra_headers() -> None:
    assert provider_request_headers("openrouter") == {}
    assert provider_request_headers("openai") == {}
    assert provider_request_headers("not-a-provider") == {}


def test_client_sends_extra_headers() -> None:
    client = OpenAIProvider(
        api_key="sk-test",
        base_url=SPEC.base_url,
        extra_headers={"User-Agent": "quartz/9.9.9", "x-opencode-session": "quartz-abc"},
    )
    headers = client._headers()
    assert headers["Authorization"] == "Bearer sk-test"
    assert headers["User-Agent"] == "quartz/9.9.9"
    assert headers["x-opencode-session"] == "quartz-abc"


def test_discovery_parses_go_limits_and_effort_levels() -> None:
    details = parse_model_detail(
        {
            "id": "glm-5.3",
            "capabilities": {"reasoning": {"effort": ["low", "high", "max"]}},
            "limit": {"context": 1_000_000, "output": 131_072},
        }
    )
    assert details is not None
    assert details.supported_efforts == ["low", "high", "max"]
    assert details.context_length == 1_000_000


def test_discovery_hides_models_that_cannot_serve_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.providers import registry
    from quartz.providers.openai import OpenAIProvider

    payload = [
        {"id": "glm-5.3", "type": "chat", "limit": {"context": 1_000_000}},
        {"id": "jev-1.14", "type": "decision"},
        {"id": "text-embedding-3-small", "type": "embedding"},
    ]
    original = OpenAIProvider.list_model_details
    monkeypatch.setattr(
        OpenAIProvider, "list_model_details", lambda self: original(self, raw=payload)
    )
    monkeypatch.setattr(registry, "resolve_provider_credentials", lambda *a, **k: ("k", SPEC.base_url, "auth.json"))
    registry.clear_models_cache()

    models, err = registry.discover_models("opencode-go", use_cache=False)
    assert err is None
    assert models == ["glm-5.3"]
    # Untyped catalogues (OpenRouter/OpenAI) keep every discovered model.
    assert registry._serves_chat(type("D", (), {"type": None})()) is True


def test_build_provider_wires_the_go_headers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from quartz.providers import selection

    monkeypatch.setenv("QUARTZ_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("QUARTZ_EFFORT_DISCOVERY", "0")
    save_provider_auth("opencode-go", "go-key")

    client, provider, model, _effort = selection.build_provider("opencode-go")
    try:
        assert provider == "opencode-go"
        assert model == SPEC.default_model
        assert client.base_url == SPEC.base_url  # type: ignore[attr-defined]
        headers: dict[str, str] = client._headers()  # type: ignore[attr-defined]
        assert headers["User-Agent"].startswith("quartz/")
        assert "x-opencode-session" in headers
    finally:
        asyncio.run(client.aclose())  # type: ignore[attr-defined]


# --- from test_google_antigravity.py ---

@pytest.fixture(autouse=True)
def _reset_caches():
    clear_antigravity_catalog_cache()
    yield
    clear_antigravity_catalog_cache()


def test_antigravity_user_agent_default_and_override(monkeypatch):
    monkeypatch.delenv("QUARTZ_ANTIGRAVITY_USER_AGENT", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_USER_AGENT", raising=False)
    ua = antigravity_user_agent()
    assert "antigravity/cli/1.5.5" in ua
    assert "cl=982146307" in ua

    monkeypatch.setenv("QUARTZ_ANTIGRAVITY_USER_AGENT", "custom-agent/2.0")
    assert antigravity_user_agent() == "custom-agent/2.0"


def test_gemini_4_runtime_routing():
    # Hydrogen routing
    rt_med, enum_med = resolve_antigravity_runtime("gemini-4-hydrogen", effort="medium")
    assert rt_med == "gemini-4-hydrogen-medium"
    assert enum_med == "MODEL_PLACEHOLDER_M526"

    rt_high, enum_high = resolve_antigravity_runtime("gemini-4-hydrogen", effort="high")
    assert rt_high == "gemini-4-hydrogen-high"
    assert enum_high == "MODEL_PLACEHOLDER_M525"

    rt_xhigh, enum_xhigh = resolve_antigravity_runtime("gemini-4-hydrogen", effort="xhigh")
    assert rt_xhigh == "gemini-4-hydrogen-xhigh"
    assert enum_xhigh == "MODEL_PLACEHOLDER_M528"

    # Neon routing
    rt_neon_med, enum_neon_med = resolve_antigravity_runtime("gemini-4-neon", effort="medium")
    assert rt_neon_med == "gemini-4-neon-medium"
    assert enum_neon_med == "MODEL_PLACEHOLDER_M533"

    rt_neon_high, enum_neon_high = resolve_antigravity_runtime("gemini-4-neon", effort="high")
    assert rt_neon_high == "gemini-4-neon-high"
    assert enum_neon_high == "MODEL_PLACEHOLDER_M532"

    # Argon routing
    rt_argon, enum_argon = resolve_antigravity_runtime("gemini-4-argon", effort="high")
    assert rt_argon == "gemini-4-argon-high"
    assert enum_argon == "MODEL_PLACEHOLDER_M417"


def test_max_output_tokens():
    assert get_max_output_tokens("gemini-4-hydrogen", "gemini-4-hydrogen-high") == 262_144
    assert get_max_output_tokens("gemini-4-neon", "gemini-4-neon-medium") == 262_144
    assert get_max_output_tokens("gemini-4-argon", "gemini-4-argon-low") == 65_536
    assert get_max_output_tokens("gemini-3.8-flash", "gemini-3.8-flash-medium") == 65_536
    assert get_max_output_tokens("claude-opus-5-5", "claude-opus-5-5-high") == 128_000
    assert get_max_output_tokens("claude-sonnet-4-6", "claude-sonnet-4-6") == 64_000
    assert get_max_output_tokens("gpt-oss-120b", "gpt-oss-120b-medium") == 32_768


def test_thinking_config_integers():
    # Gemini 4 with reasoning levels
    high_cfg = get_thinking_config("gemini-4-hydrogen", "gemini-4-hydrogen-high", "high")
    assert high_cfg == {"includeThoughts": True, "thinkingBudget": -1, "thinkingLevel": "HIGH"}

    med_cfg = get_thinking_config("gemini-4-hydrogen", "gemini-4-hydrogen-medium", "medium")
    assert med_cfg == {"includeThoughts": True, "thinkingBudget": 4000, "thinkingLevel": "MEDIUM"}

    low_cfg = get_thinking_config("gemini-4-hydrogen", "gemini-4-hydrogen-low", "low")
    assert low_cfg == {"includeThoughts": True, "thinkingBudget": 1000, "thinkingLevel": "LOW"}

    # Gemini 4 rejects thinkingBudget 0, so off returns None
    off_cfg = get_thinking_config("gemini-4-hydrogen", "gemini-4-hydrogen-low", "off")
    assert off_cfg is None

    # Claude thinking budget
    claude_cfg = get_thinking_config("claude-sonnet-4-6", "claude-sonnet-4-6", "high")
    assert claude_cfg == {"includeThoughts": True, "thinkingBudget": 1024, "thinkingLevel": "HIGH"}

    # GPT-OSS thinking budget
    gpt_cfg = get_thinking_config("gpt-oss-120b", "gpt-oss-120b-medium", "medium")
    assert gpt_cfg == {"includeThoughts": True, "thinkingBudget": 8192, "thinkingLevel": "MEDIUM"}


def test_build_cloudcode_request_gemini_4_labels_and_envelope():
    messages = [
        {"role": "user", "content": "What is the speed of light?"}
    ]
    envelope = build_cloudcode_request("gemini-4-hydrogen", "project-abc", messages, effort="high")
    assert envelope["model"] == "gemini-4-hydrogen-high"
    assert envelope["project"] == "project-abc"
    req = envelope["request"]

    # Generation config
    gen_cfg = req["generationConfig"]
    assert gen_cfg["maxOutputTokens"] == 262_144
    assert gen_cfg["thinkingConfig"]["thinkingBudget"] == -1
    assert gen_cfg["thinkingConfig"]["thinkingLevel"] == "HIGH"

    # Labels
    labels = req["labels"]
    assert labels["model_enum"] == "MODEL_PLACEHOLDER_M525"
    assert labels["used_claude"] == "false"
    assert labels["used_non_gemini_model"] == "false"
    assert "sessionId" in req


def test_system_prompt_folding(monkeypatch):
    monkeypatch.setenv("QUARTZ_INLINE_SYSTEM", "1")
    messages = [
        {"role": "system", "content": "Instruction A"},
        {"role": "system", "content": "Instruction B"},
        {"role": "user", "content": "User question"},
    ]
    envelope = build_cloudcode_request("gemini-4-neon", "proj-x", messages, effort="medium")
    req = envelope["request"]

    assert "systemInstruction" not in req
    first_part = req["contents"][0]["parts"][0]["text"]
    assert "Instruction A" in first_part
    assert "Instruction B" in first_part
    assert req["contents"][0]["parts"][1]["text"] == "User question"


def test_discover_antigravity_models_success():
    fake_payload = {
        "models": {
            "gemini-4-hydrogen-high": {
                "displayName": "Gemini 4 Hydrogen (High)",
                "model": "MODEL_PLACEHOLDER_M525",
            },
            "gemini-4-hydrogen-low": {
                "displayName": "Gemini 4 Hydrogen (Low)",
                "model": "MODEL_PLACEHOLDER_M527",
            },
            "gemini-4-neon-medium": {
                "displayName": "Gemini 4 Neon (Medium)",
                "model": "MODEL_PLACEHOLDER_M533",
            },
            "tab_preview": {
                "displayName": "Tab Preview",
                "model": "MODEL_PLACEHOLDER_M99",
            },
        }
    }

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = fake_payload

    with patch("quartz.providers.google.load_google_credentials") as mock_creds,          patch("httpx2.post", return_value=mock_resp):
        mock_creds.return_value = GoogleCredentials("tok", "ref", 9999999999, "proj-1")

        models = discover_antigravity_models(force=True)
        assert "gemini-4-hydrogen" in models
        assert "gemini-4-neon" in models
        assert "tab_preview" not in models

        # Check dynamic enum was cached
        assert get_model_enum("gemini-4-hydrogen-high") == "MODEL_PLACEHOLDER_M525"


def test_discover_models_registry_google():
    models, err = discover_models("google")
    assert err is None
    assert "gemini-4-hydrogen" in models
    assert "gemini-4-neon" in models
    assert "gemini-3.8-flash" in models


def test_registry_fallback_when_unauthenticated(monkeypatch):
    with patch("quartz.providers.google.load_google_credentials", return_value=None):
        models = discover_antigravity_models(force=True)
        assert models == list(STATIC_ANTIGRAVITY_MODELS)
        assert "gemini-4-hydrogen" in models
