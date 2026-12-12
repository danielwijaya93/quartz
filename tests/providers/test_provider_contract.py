"""The provider contract every backend must satisfy, plus async streaming parity.

Merged from `test_provider_contract.py`, `test_async_providers.py`.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx2
import pytest

from quartz.auth.store import load_provider_auth, save_provider_auth, update_auth_json
from quartz.errors import (
    AuthenticationError,
    ContextOverflowError,
    ProviderError,
    RateLimitError,
)
from quartz.providers.base import (
    CompletionResult,
    SSEStreamHandle,
    StreamEvent,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    ToolCallDelta,
    Usage,
    UsageEvent,
    collect_completion,
)
from quartz.providers.http_pool import (
    close_shared_async_http_clients,
    get_shared_async_http_client,
)
from quartz.providers.openai import OpenAIProvider, _openai_events

# --- from test_provider_contract.py ---

class _FakeStreamResp:
    def __init__(
        self,
        status_code: int,
        lines: list[str] | None = None,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._lines = lines or []
        self._body = body
        self.headers = headers or {}
        self.exit_count = 0

    async def __aenter__(self) -> _FakeStreamResp:
        return self

    async def __aexit__(self, *args: Any) -> bool:
        self.exit_count += 1
        return False

    async def aread(self) -> bytes:
        return self._body

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._lines:
            yield line


class _FakePostResp:
    def __init__(
        self,
        status_code: int,
        payload: Any = None,
        text: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.headers = headers or {}

    def json(self) -> Any:
        return self._payload


def _make_provider(
    stream_responses: list[_FakeStreamResp],
) -> Any:
    idx = [0]

    class _FakeAsyncHTTP:
        def stream(self, *args: Any, **kwargs: Any) -> _FakeStreamResp:
            del args, kwargs
            resp = stream_responses[idx[0]]
            idx[0] += 1
            return resp

        async def aclose(self) -> None:
            pass

    return OpenAIProvider(
        api_key="sk-test",
        base_url="https://example.test/v1",
        async_http_client=_FakeAsyncHTTP(),  # type: ignore[arg-type]
    )


def _sse_lines_for() -> list[str]:
    return [
        'data: {"choices": [{"delta": {"reasoning_content": "Let me think."}}]}',
        "",
        'data: {"choices": [{"delta": {"content": "Hello "}}]}',
        "",
        'data: {"choices": [{"delta": {"content": "world"}}]}',
        "",
        'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "thought_signature": "sig_1", "function": {"name": "ipython", "arguments": "{\\"code\\": \\"1+1\\"}"}}]}}]}',
        "",
        'data: {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 25, "prompt_tokens_details": {"cached_tokens": 40}}}',
        "",
        "data: [DONE]",
        "",
    ]


async def test_contract_streaming_events_and_complete_parity(
) -> None:
    lines = _sse_lines_for()
    p1 = _make_provider([_FakeStreamResp(200, lines=lines)])
    async with await p1.stream("m", [{"role": "user", "content": "hi"}]) as stream:
        events = [e async for e in stream]

    thinking = [e.text for e in events if isinstance(e, ThinkingDelta)]
    texts = [e.text for e in events if isinstance(e, TextDelta)]
    tcs = [e for e in events if isinstance(e, ToolCallDelta)]
    usages = [e.usage for e in events if isinstance(e, UsageEvent)]

    assert thinking == ["Let me think."]
    assert "".join(texts) == "Hello world"
    assert len(tcs) == 1
    assert tcs[0].name == "ipython"
    assert tcs[0].meta["thought_signature"] == "sig_1"
    assert json.loads(tcs[0].arguments_delta) == {"code": "1+1"}
    assert len(usages) == 1
    assert usages[0].input_tokens == 100
    assert usages[0].output_tokens == 25
    assert usages[0].cached_tokens == 40

    # collect_completion parity
    p2 = _make_provider([_FakeStreamResp(200, lines=lines)])
    comp = await collect_completion(await p2.stream("m", [{"role": "user", "content": "hi"}]))
    assert comp.text == "Hello world"
    assert len(comp.tool_calls) == 1
    assert comp.tool_calls[0].meta["thought_signature"] == "sig_1"
    assert comp.usage.input_tokens == 100
    assert comp.usage.output_tokens == 25
    assert comp.usage.cached_tokens == 40


async def test_contract_multiline_sse_and_midstream_errors(
) -> None:
    # Multi-line data: frame
    multiline = [
        'data: {"choices": [',
        'data: {"delta": {"content": "split"}}]}',
        "",
        "data: [DONE]",
        "",
    ]
    p_multi = _make_provider([_FakeStreamResp(200, lines=multiline)])
    async with await p_multi.stream("m", [{"role": "user", "content": "hi"}]) as stream:
        events = [e async for e in stream]
    assert [e.text for e in events if isinstance(e, TextDelta)] == ["split"]

    # Mid-stream {"error": ...} raises ProviderError
    err_lines = ['data: {"error": {"code": 503, "message": "overloaded"}}', ""]
    p_err = _make_provider([_FakeStreamResp(200, lines=err_lines)])
    with pytest.raises(ProviderError) as exc_info:
        async with await p_err.stream("m", [{"role": "user", "content": "hi"}]) as s:
            _ = [e async for e in s]
    assert exc_info.value.status_code == 503

    # Mid-stream {"error": {"code": "<string>"}} does not crash with ValueError
    str_err_lines = ['data: {"error": {"code": "context_length_exceeded", "message": "too long"}}', ""]
    p_str_err = _make_provider([_FakeStreamResp(200, lines=str_err_lines)])
    with pytest.raises(ContextOverflowError):
        async with await p_str_err.stream("m", [{"role": "user", "content": "hi"}]) as s:
            _ = [e async for e in s]

    str_unknown_lines = ['data: {"error": {"code": "server_error", "message": "boom"}}', ""]
    p_str_unk = _make_provider([_FakeStreamResp(200, lines=str_unknown_lines)])
    with pytest.raises(ProviderError) as unk_exc:
        async with await p_str_unk.stream("m", [{"role": "user", "content": "hi"}]) as s:
            _ = [e async for e in s]
    assert unk_exc.value.status_code == 500

    # Malformed JSON raises ProviderError
    bad_json = ["data: {not-valid-json", ""]
    p_bad = _make_provider([_FakeStreamResp(200, lines=bad_json)])
    with pytest.raises(ProviderError, match="malformed SSE payload"):
        async with await p_bad.stream("m", [{"role": "user", "content": "hi"}]) as s:
            _ = [e async for e in s]


async def test_contract_http_error_mapping() -> None:
    # 400 context overflow (new markers)
    p_ovf = _make_provider(
        [_FakeStreamResp(400, body=b"too many input tokens for this model")],
    )
    with pytest.raises(ContextOverflowError):
        await p_ovf.stream("m", [{"role": "user", "content": "hi"}])

    # 413 context overflow
    p_413 = _make_provider(
        [_FakeStreamResp(413, body=b"request too large")],
    )
    with pytest.raises(ContextOverflowError):
        await p_413.stream("m", [{"role": "user", "content": "hi"}])

    # 403 AuthenticationError
    p_403 = _make_provider(
        [_FakeStreamResp(403, body=b"forbidden")],
    )
    with pytest.raises(AuthenticationError) as exc_403:
        await p_403.stream("m", [{"role": "user", "content": "hi"}])
    assert exc_403.value.status_code == 403

    # 429 RateLimitError with Retry-After
    p_429 = _make_provider(
        [_FakeStreamResp(429, body=b"slow down", headers={"Retry-After": "12.5"})],
    )
    with pytest.raises(RateLimitError) as exc_429:
        await p_429.stream("m", [{"role": "user", "content": "hi"}])
    assert exc_429.value.status_code == 429
    assert exc_429.value.retry_after == 12.5

    # 502 ProviderError
    p_502 = _make_provider(
        [_FakeStreamResp(502, body=b"bad gateway")],
    )
    with pytest.raises(ProviderError) as exc_502:
        await p_502.stream("m", [{"role": "user", "content": "hi"}])
    assert exc_502.value.status_code == 502
    assert not isinstance(exc_502.value, (ContextOverflowError, AuthenticationError, RateLimitError))


async def test_contract_cross_thread_close_preempts_stream(
) -> None:
    first_yielded = asyncio.Event()
    closed_event = asyncio.Event()

    class _BlockingResp(_FakeStreamResp):
        async def __aexit__(self, *args: Any) -> bool:
            closed_event.set()
            return await super().__aexit__(*args)

        async def aiter_lines(self) -> AsyncIterator[str]:
            yield 'data: {"choices": [{"delta": {"content": "one"}}]}'
            yield ""
            first_yielded.set()
            await asyncio.wait_for(closed_event.wait(), timeout=2.0)
            yield 'data: {"choices": [{"delta": {"content": "two"}}]}'
            yield ""

    provider = _make_provider([_BlockingResp(200)])
    handle = await provider.stream("m", [{"role": "user", "content": "hi"}])

    async def _closer() -> None:
        await asyncio.wait_for(first_yielded.wait(), timeout=2.0)
        await handle.aclose()

    closer_task = asyncio.create_task(_closer())
    events = [e async for e in handle]
    await closer_task

    assert [e.text for e in events if isinstance(e, TextDelta)] == ["one"]


def test_openai_build_body_keeps_reasoning_effort_for_openrouter() -> None:
    """Live-wire probe: ``reasoning: {effort}`` does NOT surface summaries for
    muse-ember tool turns; the conventional ``reasoning_effort`` does, so
    Quartz keeps sending it (OpenRouter accepts and streams with it)."""
    client = OpenAIProvider(api_key="sk-test", base_url="https://openrouter.ai/api/v1")
    body = client._build_body(model="m", messages=[], tools=None, stream=True, effort="high")
    assert body["reasoning_effort"] == "high"
    assert "reasoning" not in body


async def test_openai_stream_parses_reasoning_details_summaries(monkeypatch: Any) -> None:
    # Simulate SSE payloads via the stream handle by monkeypatching aiter_sse_events.
    import quartz.providers.openai as oc
    from quartz.providers.base import ThinkingDelta

    payloads = [
        {
            "choices": [
                {
                    "delta": {
                        "reasoning": "short plan",
                        "reasoning_details": [
                            {"type": "reasoning.summary", "summary": "summary text"},
                            {"type": "reasoning.encrypted", "data": "opaque"},
                        ],
                    }
                }
            ]
        },
        {"choices": [{"delta": {"content": "hi"}}]},
    ]

    class _FakeCtx:
        async def __aexit__(self, *a: Any) -> None:
            pass

    handle = SSEStreamHandle(
        _FakeCtx(),
        _FakeStreamResp(200),
        provider="test",
        parse=oc._openai_events,
    )

    async def _fake_aiter(resp: Any, provider: str, is_closed: Any) -> AsyncIterator[dict[str, Any]]:
        del resp, provider, is_closed
        for item in payloads:
            yield item

    monkeypatch.setattr("quartz.providers.base.aiter_sse_events", _fake_aiter)
    events = [e async for e in handle]
    thinking = [e.text for e in events if isinstance(e, ThinkingDelta)]
    assert thinking == ["short plan", "summary text"]


async def test_openai_non_streaming_preserves_thought_signature_and_capability_fallback(
    monkeypatch: Any,
) -> None:
    seen_bodies: list[dict[str, Any]] = []

    class _FakePostClient:
        async def post(self, url: str, json: dict[str, Any], headers: dict[str, str]) -> _FakePostResp:
            del url, headers
            seen_bodies.append(dict(json))
            if len(seen_bodies) == 1:
                return _FakePostResp(400, text="Unknown parameter: reasoning_effort")
            return _FakePostResp(
                200,
                payload={
                    "choices": [
                        {
                            "message": {
                                "content": "ok",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "thought_signature": "sig_nonstream",
                                        "function": {"name": "ipython", "arguments": "{}"},
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )

    client = OpenAIProvider(
        api_key="sk-test",
        base_url="https://example.test/v1",
        async_http_client=_FakePostClient(),  # type: ignore[arg-type]
    )
    res = await client.complete("m", [{"role": "user", "content": "hi"}], effort="high")

    assert len(seen_bodies) == 2
    assert "reasoning_effort" in seen_bodies[0]
    assert "reasoning_effort" not in seen_bodies[1]
    assert client.capabilities.reasoning_effort is False
    assert res.tool_calls[0].meta["thought_signature"] == "sig_nonstream"


async def test_openai_stream_accumulates_reasoning_details_and_reasoning_content() -> None:
    lines = [
        "data: "
        + json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "reasoning_content": "Step 1. ",
                            "reasoning_details": [
                                {
                                    "index": 1,
                                    "id": "rs_enc",
                                    "type": "reasoning.encrypted",
                                    "format": "openai-responses-v1",
                                    "data": "part1-",
                                }
                            ],
                        }
                    }
                ]
            }
        ),
        "",
        "data: "
        + json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "reasoning_content": "Step 2.",
                            "reasoning_details": [
                                {
                                    "index": 0,
                                    "id": "rs_sum",
                                    "type": "reasoning.summary",
                                    "format": "openai-responses-v1",
                                    "summary": "Brief ",
                                },
                                {
                                    "index": 1,
                                    "type": "reasoning.encrypted",
                                    "data": "part2",
                                },
                            ],
                        }
                    }
                ]
            }
        ),
        "",
        "data: "
        + json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "reasoning_details": [
                                {
                                    "index": 0,
                                    "id": "rs_sum",
                                    "type": "reasoning.summary",
                                    "summary": "plan.",
                                },
                                {
                                    "index": 2,
                                    "type": "reasoning.text",
                                    "format": "anthropic-claude-v1",
                                    "text": "Raw ",
                                },
                            ]
                        }
                    }
                ]
            }
        ),
        "",
        "data: "
        + json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "reasoning_details": [
                                {
                                    "index": 2,
                                    "type": "reasoning.text",
                                    "text": "trace",
                                },
                                {
                                    "index": 2,
                                    "type": "reasoning.text",
                                    "signature": "sig_123",
                                },
                            ]
                        }
                    }
                ]
            }
        ),
        "",
        "data: " + json.dumps({"choices": [{"delta": {"content": "Answer"}}]}),
        "",
        "data: [DONE]",
        "",
    ]

    p = _make_provider([_FakeStreamResp(200, lines=lines)])
    res = await collect_completion(await p.stream("m", [{"role": "user", "content": "hi"}]))

    assert res.text == "Answer"
    assert res.reasoning_content == "Step 1. Step 2."
    assert res.reasoning_details == [
        {
            "index": 0,
            "id": "rs_sum",
            "type": "reasoning.summary",
            "format": "openai-responses-v1",
            "summary": "Brief plan.",
        },
        {
            "index": 1,
            "id": "rs_enc",
            "type": "reasoning.encrypted",
            "format": "openai-responses-v1",
            "data": "part1-part2",
        },
        {
            "index": 2,
            "type": "reasoning.text",
            "format": "anthropic-claude-v1",
            "text": "Raw trace",
            "signature": "sig_123",
        },
    ]


def test_reasoning_details_accumulator_handles_index_collisions_without_clobbering() -> None:
    from quartz.providers.base import ReasoningDetailsAccumulator

    acc = ReasoningDetailsAccumulator()
    acc.extend(
        [
            {"index": 0, "id": "r1", "type": "reasoning.summary", "summary": "Plan "},
            {"index": 0, "id": "r2", "type": "reasoning.encrypted", "data": "opaque_a"},
        ]
    )
    acc.extend(
        [
            {"index": 0, "id": "r1", "type": "reasoning.summary", "summary": "done"},
            {"index": 0, "id": "r2", "type": "reasoning.encrypted", "data": "_b"},
        ]
    )
    assert acc.build() == [
        {"index": 0, "id": "r1", "type": "reasoning.summary", "summary": "Plan done"},
        {"index": 0, "id": "r2", "type": "reasoning.encrypted", "data": "opaque_a_b"},
    ]


async def test_openai_non_streaming_preserves_reasoning_fields_and_sends_verbatim() -> None:
    from quartz.core.loop_model import _completion_to_dict

    seen_bodies: list[dict[str, Any]] = []
    expected_details = [
        {"index": 0, "id": "rs_1", "type": "reasoning.summary", "summary": "Thought"},
        {"index": 1, "id": "rs_2", "type": "reasoning.encrypted", "data": "cipher"},
    ]

    class _FakePostClient:
        async def post(self, url: str, json: dict[str, Any], headers: dict[str, str]) -> _FakePostResp:
            del url, headers
            seen_bodies.append(dict(json))
            if len(seen_bodies) == 1:
                return _FakePostResp(
                    200,
                    payload={
                        "choices": [
                            {
                                "message": {
                                    "content": None,
                                    "reasoning_content": "Internal chain",
                                    "reasoning_details": expected_details,
                                    "tool_calls": [
                                        {
                                            "id": "call_1",
                                            "function": {"name": "ipython", "arguments": '{"code": "1+1"}'},
                                        }
                                    ],
                                }
                            }
                        ],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    },
                )
            return _FakePostResp(
                200,
                payload={
                    "choices": [{"message": {"content": "2"}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 2},
                },
            )

    client = OpenAIProvider(
        api_key="sk-test",
        base_url="https://openrouter.ai/api/v1",
        async_http_client=_FakePostClient(),  # type: ignore[arg-type]
    )
    res1 = await client.complete("meta/muse-ember", [{"role": "user", "content": "1+1"}])
    assert res1.reasoning_content == "Internal chain"
    assert res1.reasoning_details == expected_details

    assistant_msg = _completion_to_dict(res1)
    assert assistant_msg["reasoning_content"] == "Internal chain"
    assert assistant_msg["reasoning_details"] == expected_details

    history = [
        {"role": "user", "content": "1+1"},
        assistant_msg,
        {"role": "tool", "tool_call_id": "call_1", "content": "2"},
    ]
    res2 = await client.complete("meta/muse-ember", history)
    assert res2.text == "2"
    sent_assistant = seen_bodies[1]["messages"][1]
    assert sent_assistant["reasoning_content"] == "Internal chain"
    assert sent_assistant["reasoning_details"] == expected_details


def test_auth_store_thread_safety(tmp_path: Path, monkeypatch: Any) -> None:
    auth_path = tmp_path / "auth.json"
    monkeypatch.setenv("QUARTZ_AUTH_FILE", str(auth_path))

    def _worker(i: int) -> None:
        save_provider_auth(f"prov_{i}", f"sk-{i}")
        update_auth_json(lambda d: d.__setitem__(f"extra_{i}", i))

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_worker, i) for i in range(20)]
        for f in futures:
            f.result(timeout=5.0)

    for i in range(20):
        creds = load_provider_auth(f"prov_{i}")
        assert creds is not None
        assert creds.api_key == f"sk-{i}"


# --- from test_async_providers.py ---

class _FakeAsyncCtx:
    def __init__(self, resp: Any) -> None:
        self._resp = resp
        self.entered = False
        self.exited = False

    async def __aenter__(self) -> Any:
        self.entered = True
        return self._resp

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.exited = True


class _FakeAsyncSSEResponse:
    def __init__(
        self,
        lines: list[str],
        *,
        status_code: int = 200,
        body_text: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self._lines = lines
        self.status_code = status_code
        self._body_text = body_text
        self.headers = headers or {}

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._lines:
            yield line

    async def aread(self) -> bytes:
        return self._body_text.encode("utf-8")


class _FakeAsyncJSONResponse:
    def __init__(
        self,
        payload: dict[str, Any],
        *,
        status_code: int = 200,
        text: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = text or json.dumps(payload)
        self.headers = headers or {}

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeAsyncClient:
    def __init__(
        self,
        *,
        stream_responses: list[_FakeAsyncSSEResponse] | None = None,
        post_responses: list[_FakeAsyncJSONResponse] | None = None,
    ) -> None:
        self._stream_responses = list(stream_responses or [])
        self._post_responses = list(post_responses or [])
        self.stream_calls: list[tuple[str, str, dict[str, Any], dict[str, str]]] = []
        self.post_calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []
        self.contexts: list[_FakeAsyncCtx] = []
        self.closed = False

    @property
    def is_closed(self) -> bool:
        return self.closed

    def stream(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> _FakeAsyncCtx:
        self.stream_calls.append((method, url, json or {}, headers or {}))
        resp = self._stream_responses.pop(0)
        ctx = _FakeAsyncCtx(resp)
        self.contexts.append(ctx)
        return ctx

    async def post(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> _FakeAsyncJSONResponse:
        self.post_calls.append((url, json or {}, headers or {}))
        return self._post_responses.pop(0)

    async def aclose(self) -> None:
        self.closed = True


def test_async_sse_stream_handle_parses_events_and_closes() -> None:
    lines = [
        ": keepalive",
        "",
        "data: " + json.dumps({"choices": [{"delta": {"reasoning_content": "plan"}}]}),
        "",
        "data: " + json.dumps({"choices": [{"delta": {"content": "hello "}}]}),
        "",
        "data: "
        + json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {"name": "read", "arguments": '{"path":'},
                                }
                            ]
                        }
                    }
                ]
            }
        ),
        "",
        "data: "
        + json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {"arguments": '"a.py"}'},
                                }
                            ]
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }
        ),
        "",
        "data: [DONE]",
        "",
    ]
    resp = _FakeAsyncSSEResponse(lines)
    ctx = _FakeAsyncCtx(resp)

    async def _run() -> tuple[list[StreamEvent], CompletionResult]:
        handle = SSEStreamHandle(ctx, resp, provider="openai", parse=_openai_events)
        events: list[StreamEvent] = []
        async with handle as stream:
            async for ev in stream:
                events.append(ev)

        # Also verify collect_completion on a direct AsyncIterator[str]
        async def _line_iter() -> AsyncIterator[str]:
            for ln in lines:
                yield ln

        handle2 = SSEStreamHandle(None, _line_iter(), provider="openai", parse=_openai_events)
        result = await collect_completion(handle2)
        return events, result

    events, result = asyncio.run(_run())
    assert ctx.exited is True
    assert any(isinstance(e, ThinkingDelta) and e.text == "plan" for e in events)
    assert any(isinstance(e, TextDelta) and e.text == "hello " for e in events)
    assert any(isinstance(e, ToolCallDelta) and e.name == "read" for e in events)
    assert any(isinstance(e, UsageEvent) and e.usage.input_tokens == 10 for e in events)
    assert result.text == "hello "
    assert result.tool_calls == [ToolCall(id="call_1", name="read", arguments='{"path":"a.py"}')]
    assert result.usage == Usage(input_tokens=10, output_tokens=5, cached_tokens=0)


def test_async_sse_stream_handle_raises_on_sse_error_and_early_close() -> None:
    err_lines = [
        "data: " + json.dumps({"error": {"code": 429, "message": "rate limit"}}),
        "",
    ]
    resp = _FakeAsyncSSEResponse(err_lines)
    ctx = _FakeAsyncCtx(resp)

    async def _run_error() -> None:
        handle = SSEStreamHandle(ctx, resp, provider="openai", parse=_openai_events)
        async with handle as stream:
            async for _ in stream:
                pass

    with pytest.raises(ProviderError) as exc_info:
        asyncio.run(_run_error())
    assert exc_info.value.status_code == 429
    assert ctx.exited is True

    # Early break should still exit ctx cleanly
    multi_lines = [
        "data: " + json.dumps({"choices": [{"delta": {"content": "one"}}]}),
        "",
        "data: " + json.dumps({"choices": [{"delta": {"content": "two"}}]}),
        "",
    ]
    resp2 = _FakeAsyncSSEResponse(multi_lines)
    ctx2 = _FakeAsyncCtx(resp2)

    async def _run_early_break() -> str:
        handle = SSEStreamHandle(ctx2, resp2, provider="openai", parse=_openai_events)
        async with handle as stream:
            async for ev in stream:
                if isinstance(ev, TextDelta):
                    return ev.text
        return ""

    assert asyncio.run(_run_early_break()) == "one"
    assert ctx2.exited is True


def test_openai_provider_astream_and_acomplete() -> None:
    sse_lines = [
        "data: " + json.dumps({"choices": [{"delta": {"content": "hi "}}]}),
        "",
        "data: "
        + json.dumps(
            {
                "choices": [{"delta": {"content": "there"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            }
        ),
        "",
        "data: [DONE]",
        "",
    ]
    client = _FakeAsyncClient(
        stream_responses=[_FakeAsyncSSEResponse(sse_lines)],
        post_responses=[
            _FakeAsyncJSONResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "content": "done",
                                "tool_calls": [
                                    {
                                        "id": "tc_1",
                                        "function": {"name": "ls", "arguments": "{}"},
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 4},
                }
            )
        ],
    )
    provider = OpenAIProvider(api_key="sk-test", base_url="https://api.example.com/v1", async_http_client=client)  # type: ignore[arg-type]

    async def _run() -> tuple[CompletionResult, CompletionResult]:
        stream_res = await collect_completion(
            await provider.stream("gpt-4o", [{"role": "user", "content": "hi"}], effort="medium")
        )
        comp_res = await provider.complete("gpt-4o", [{"role": "user", "content": "hi"}])
        await provider.aclose()
        return stream_res, comp_res

    stream_res, comp_res = asyncio.run(_run())
    assert stream_res.text == "hi there"
    assert stream_res.usage == Usage(input_tokens=12, output_tokens=3)
    assert comp_res.text == "done"
    assert comp_res.tool_calls == [ToolCall(id="tc_1", name="ls", arguments="{}")]
    assert comp_res.usage == Usage(input_tokens=8, output_tokens=4)
    # Injected client is not owned, so aclose() must not close it
    assert client.closed is False


def test_openai_provider_astream_error_downgrade_and_owned_aclose() -> None:
    err_400 = _FakeAsyncSSEResponse(
        [],
        status_code=400,
        body_text="Unsupported parameter: stream_options",
    )
    ok_200 = _FakeAsyncSSEResponse(
        ["data: " + json.dumps({"choices": [{"delta": {"content": "ok"}}]}), "", "data: [DONE]", ""]
    )
    err_500 = _FakeAsyncSSEResponse([], status_code=500, body_text="internal error")
    client = _FakeAsyncClient(stream_responses=[err_400, ok_200, err_500])
    provider = OpenAIProvider(api_key="sk-test", async_http_client=client)  # type: ignore[arg-type]

    async def _run() -> CompletionResult:
        res = await collect_completion(
            await provider.stream("gpt-4o", [{"role": "user", "content": "hi"}])
        )
        with pytest.raises(ProviderError) as exc_info:
            await provider.stream("gpt-4o", [{"role": "user", "content": "hi"}])
        assert exc_info.value.status_code == 500
        return res

    res = asyncio.run(_run())
    assert res.text == "ok"
    assert provider.capabilities.stream_options is False
    assert all(ctx.exited for ctx in client.contexts)

    # Owned client closes on aclose()
    owned_client = _FakeAsyncClient()
    owned_provider = OpenAIProvider(api_key="sk-test")
    owned_provider._async_client = owned_client  # type: ignore[assignment]
    owned_provider._owns_async_http = True
    asyncio.run(owned_provider.aclose())
    assert owned_client.closed is True


def test_shared_async_http_client_per_loop_and_close() -> None:
    async def _get_pair() -> tuple[httpx2.AsyncClient, httpx2.AsyncClient, httpx2.AsyncClient]:
        c1 = get_shared_async_http_client(10.0)
        c2 = get_shared_async_http_client(10.0)
        c3 = get_shared_async_http_client(20.0)
        return c1, c2, c3

    c1, c2, c3 = asyncio.run(_get_pair())
    assert c1 is c2
    assert c1 is not c3

    async def _get_in_new_loop() -> httpx2.AsyncClient:
        c_new = get_shared_async_http_client(10.0)
        assert c_new is not c1
        await close_shared_async_http_clients()
        return c_new

    c_new = asyncio.run(_get_in_new_loop())
    assert c_new.is_closed is True
