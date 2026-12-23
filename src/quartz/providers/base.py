"""Unified async provider protocol, stream events, and shared SSE framing."""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import json
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from typing import Any, Protocol, cast

from quartz.errors import ProviderError, is_context_overflow, provider_error


@dataclasses.dataclass
class ProviderCapabilities:
    reasoning_effort: bool = True
    stream_options: bool = True
    vision: bool = True
    video_as_file: bool = False


@dataclasses.dataclass
class ToolCall:
    id: str
    name: str
    arguments: str
    meta: dict[str, str] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float | None = None


@dataclasses.dataclass
class TextDelta:
    text: str


@dataclasses.dataclass
class ThinkingDelta:
    text: str


@dataclasses.dataclass
class ReasoningContentDelta:
    text: str


@dataclasses.dataclass
class ReasoningDetailsDelta:
    details: list[dict[str, Any]]


@dataclasses.dataclass
class ToolCallDelta:
    index: int
    id: str | None = None
    name: str | None = None
    arguments_delta: str = ""
    meta: dict[str, str] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class UsageEvent:
    usage: Usage


type StreamEvent = (
    TextDelta | ThinkingDelta | ReasoningContentDelta | ReasoningDetailsDelta | ToolCallDelta | UsageEvent
)


@dataclasses.dataclass
class CompletionResult:
    text: str
    tool_calls: list[ToolCall] = dataclasses.field(default_factory=list)
    usage: Usage = dataclasses.field(default_factory=Usage)
    reasoning_content: str | None = None
    reasoning_details: list[dict[str, Any]] | None = None


class StreamHandle(Protocol):
    def __aiter__(self) -> AsyncIterator[StreamEvent]: ...
    async def aclose(self) -> None: ...
    async def __aenter__(self) -> StreamHandle: ...
    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None: ...


class LLMProvider(Protocol):
    @property
    def capabilities(self) -> ProviderCapabilities: ...

    async def stream(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
        *,
        effort: str | None = None,
    ) -> StreamHandle: ...

    async def complete(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
        *,
        effort: str | None = None,
    ) -> CompletionResult: ...

    def list_models(self) -> list[str]: ...
    async def aclose(self) -> None: ...


def _coerce_error_status(err: dict[str, Any], serialized: str) -> int:
    """Resolve an HTTP-like status code from an SSE error dict without crashing on string codes."""
    raw_code = err.get("code")
    if isinstance(raw_code, int) and not isinstance(raw_code, bool):
        return raw_code
    if isinstance(raw_code, str) and raw_code.strip().isdigit():
        return int(raw_code.strip())
    raw_status = err.get("status") if err.get("status") is not None else err.get("status_code")
    if isinstance(raw_status, int) and not isinstance(raw_status, bool):
        return raw_status
    if isinstance(raw_status, str) and raw_status.strip().isdigit():
        return int(raw_status.strip())
    if is_context_overflow(400, serialized):
        return 400
    if isinstance(raw_code, str):
        lowered = raw_code.strip().lower()
        if lowered in ("rate_limit_exceeded", "too_many_requests"):
            return 429
        if lowered in ("invalid_api_key", "authentication_error", "unauthorized", "permission_denied"):
            return 401
    return 500


def _parse_sse_frame(data_lines: list[str], *, provider: str) -> dict[str, Any] | None:
    """Parse one flushed SSE data frame; return None on [DONE] or empty."""
    data_str = "\n".join(data_lines).strip()
    if not data_str:
        return None
    if data_str == "[DONE]":
        return None
    try:
        payload = json.loads(data_str)
    except json.JSONDecodeError as exc:
        raise ProviderError(
            f"{provider} sent malformed SSE payload",
            provider=provider,
            detail=data_str[:500],
        ) from exc

    if isinstance(payload, dict) and payload.get("error") is not None:
        err = payload["error"]
        if isinstance(err, dict):
            serialized = json.dumps(err)
            code = _coerce_error_status(err, serialized)
            raise provider_error(provider, code, serialized)
        raise provider_error(provider, 500, str(err))

    if not isinstance(payload, dict):
        raise ProviderError(
            f"{provider} sent non-object SSE payload",
            provider=provider,
            detail=data_str[:500],
        )
    return payload


def _feed_sse_line(
    raw_line: str | bytes,
    data_lines: list[str],
    *,
    provider: str,
) -> tuple[bool, dict[str, Any] | None]:
    """Process one SSE line; return ``(done, parsed_payload_or_none)``."""
    if isinstance(raw_line, bytes):
        raw_line = raw_line.decode("utf-8", errors="replace")
    line = raw_line.rstrip("\r\n")
    if line == "":
        if data_lines:
            frame = list(data_lines)
            data_lines.clear()
            if "\n".join(frame).strip() == "[DONE]":
                return True, None
            return False, _parse_sse_frame(frame, provider=provider)
        return False, None
    if line.startswith(":"):
        return False, None
    if line.startswith("data:"):
        val = line[5:]
        if val.startswith(" "):
            val = val[1:]
        data_lines.append(val)
    return False, None


def _flush_sse_lines(
    data_lines: list[str],
    *,
    provider: str,
) -> dict[str, Any] | None:
    """Flush any trailing buffered SSE lines at EOF."""
    if not data_lines:
        return None
    if "\n".join(data_lines).strip() == "[DONE]":
        return None
    return _parse_sse_frame(data_lines, provider=provider)


async def aiter_sse_events(
    resp: Any,
    *,
    provider: str,
    is_closed: Callable[[], bool] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Yield decoded JSON objects from an async SSE response stream."""
    data_lines: list[str] = []
    lines_fn = getattr(resp, "aiter_lines", None)
    line_iter: AsyncIterator[str | bytes] = (
        cast(AsyncIterator[str | bytes], cast(Any, lines_fn)()) if callable(lines_fn) else resp
    )
    async for raw_line in line_iter:
        if is_closed is not None and is_closed():
            return
        done, parsed = _feed_sse_line(raw_line, data_lines, provider=provider)
        if done:
            return
        if parsed is not None:
            yield parsed

    if not (is_closed is not None and is_closed()):
        parsed = _flush_sse_lines(data_lines, provider=provider)
        if parsed is not None:
            yield parsed


class SSEStreamHandle:
    """Async StreamHandle over an async SSE response or line iterator."""

    def __init__(
        self,
        ctx: Any,
        resp: Any,
        *,
        provider: str,
        parse: Callable[[dict[str, Any]], Iterable[StreamEvent]],
    ) -> None:
        self._ctx = ctx
        self._resp = resp
        self._provider = provider
        self._parse = parse
        self._closed = False

    async def __aenter__(self) -> SSEStreamHandle:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        ctx = self._ctx
        self._ctx = None
        if ctx is not None:
            aexit = getattr(ctx, "__aexit__", None)
            if callable(aexit):
                with contextlib.suppress(Exception):
                    await cast(Any, aexit)(None, None, None)
            else:
                exit_fn = getattr(ctx, "__exit__", None)
                if callable(exit_fn):
                    with contextlib.suppress(Exception):
                        exit_fn(None, None, None)

    async def __aiter__(self) -> AsyncIterator[StreamEvent]:
        try:
            async for payload in aiter_sse_events(
                self._resp,
                provider=self._provider,
                is_closed=lambda: self._closed,
            ):
                for event in self._parse(payload):
                    yield event
        finally:
            await self.aclose()


_REASONING_APPEND_KEYS: frozenset[str] = frozenset({"text", "summary", "data", "signature"})


def _same_nonempty_str(a: Any, b: Any) -> bool | None:
    if isinstance(a, str) and a and isinstance(b, str) and b:
        return a == b
    return None


def _find_matching_detail(
    items: list[dict[str, Any]],
    detail: dict[str, Any],
    *,
    single_item_delta: bool,
    prior_count: int,
) -> dict[str, Any] | None:
    detail_id = detail.get("id")
    if isinstance(detail_id, str) and detail_id:
        for existing in reversed(items):
            if existing.get("id") == detail_id:
                return existing

    detail_idx = detail.get("index")
    if isinstance(detail_idx, int) and not isinstance(detail_idx, bool):
        detail_type = detail.get("type")
        for existing in reversed(items):
            if existing.get("index") != detail_idx:
                continue
            if _same_nonempty_str(existing.get("id"), detail_id) is False:
                continue
            if _same_nonempty_str(existing.get("type"), detail_type) is False:
                continue
            return existing
        return None

    detail_type = detail.get("type")
    if single_item_delta and prior_count > 0 and detail_type in ("reasoning.text", "reasoning.summary"):
        tail = items[prior_count - 1]
        tail_idx = tail.get("index")
        tail_id = tail.get("id")
        if (
            tail.get("type") == detail_type
            and not (isinstance(tail_id, str) and tail_id)
            and not (isinstance(tail_idx, int) and not isinstance(tail_idx, bool))
        ):
            return tail
    return None


def _clone_value(val: Any) -> Any:
    if val is None or isinstance(val, (str, int, float, bool, bytes)):
        return val
    return copy.deepcopy(val)


def _merge_reasoning_detail(
    target: dict[str, Any],
    delta: dict[str, Any],
    append_bufs: dict[str, list[str]] | None = None,
) -> None:
    for key, val in delta.items():
        if key in _REASONING_APPEND_KEYS:
            if val is None:
                if key not in target and (append_bufs is None or key not in append_bufs):
                    target[key] = None
            elif isinstance(val, str):
                if append_bufs is not None:
                    buf = append_bufs.get(key)
                    if buf is None:
                        existing = target.get(key)
                        buf = [existing] if isinstance(existing, str) else []
                        append_bufs[key] = buf
                    buf.append(val)
                else:
                    existing = target.get(key)
                    target[key] = (existing + val) if isinstance(existing, str) else val
            else:
                if append_bufs is not None:
                    append_bufs.pop(key, None)
                target[key] = _clone_value(val)
        elif val is not None or key not in target:
            target[key] = _clone_value(val)


class ReasoningDetailsAccumulator:
    """Merge streamed OpenRouter ``reasoning_details`` delta lists by ``id`` / ``index``."""

    def __init__(self) -> None:
        self._items: list[dict[str, Any]] = []
        self._append_bufs: dict[int, dict[str, list[str]]] = {}

    def clear(self) -> None:
        self._items.clear()
        self._append_bufs.clear()

    def extend(self, details: Sequence[dict[str, Any]]) -> None:
        prior_count = len(self._items)
        single_item = len(details) == 1
        for detail in details:
            if not isinstance(detail, dict):
                continue
            target = _find_matching_detail(
                self._items,
                detail,
                single_item_delta=single_item,
                prior_count=prior_count,
            )
            if target is None:
                self._items.append({k: _clone_value(v) for k, v in detail.items()})
            else:
                bufs = self._append_bufs.setdefault(id(target), {})
                _merge_reasoning_detail(target, detail, append_bufs=bufs)

    def build(self) -> list[dict[str, Any]] | None:
        if not self._items:
            return None
        items: list[dict[str, Any]] = []
        for raw in self._items:
            item = {k: _clone_value(v) for k, v in raw.items()}
            bufs = self._append_bufs.get(id(raw))
            if bufs:
                for key, parts in bufs.items():
                    item[key] = "".join(parts)
            items.append(item)
        if all(isinstance(item.get("index"), int) and not isinstance(item.get("index"), bool) for item in items):
            items.sort(key=lambda item: int(item["index"]))
        return items


class _CompletionAccumulator:
    """Shared event accumulator for completion collection."""

    def __init__(self) -> None:
        self.text_parts: list[str] = []
        self.thinking_parts: list[str] = []
        self.reasoning_content_parts: list[str] = []
        self.reasoning_details_acc = ReasoningDetailsAccumulator()
        self.tc_acc: dict[int, dict[str, Any]] = {}
        self.usage = Usage()

    def clear(self) -> None:
        self.text_parts.clear()
        self.thinking_parts.clear()
        self.reasoning_content_parts.clear()
        self.reasoning_details_acc.clear()
        self.tc_acc.clear()
        self.usage = Usage()

    @property
    def thinking_text(self) -> str:
        return "".join(self.thinking_parts)

    def feed(self, event: StreamEvent) -> None:
        if isinstance(event, TextDelta):
            self.text_parts.append(event.text)
        elif isinstance(event, ThinkingDelta):
            if event.text:
                self.thinking_parts.append(event.text)
        elif isinstance(event, ReasoningContentDelta):
            if event.text:
                self.reasoning_content_parts.append(event.text)
        elif isinstance(event, ReasoningDetailsDelta):
            self.reasoning_details_acc.extend(event.details)
        elif isinstance(event, ToolCallDelta):
            entry = self.tc_acc.setdefault(
                event.index,
                {"id": "", "name": "", "arguments": [], "meta": {}},
            )
            if event.id:
                entry["id"] = event.id
            if event.name:
                entry["name"] += event.name
            if event.arguments_delta:
                entry["arguments"].append(event.arguments_delta)
            if event.meta:
                entry["meta"].update(event.meta)
        elif isinstance(event, UsageEvent):
            self.usage = event.usage

    def build(self) -> CompletionResult:
        tool_calls = [
            ToolCall(
                id=entry["id"],
                name=entry["name"],
                arguments="".join(entry["arguments"]),
                meta=entry["meta"],
            )
            for _, entry in sorted(self.tc_acc.items())
        ]
        return CompletionResult(
            text="".join(self.text_parts),
            tool_calls=tool_calls,
            usage=self.usage,
            reasoning_content="".join(self.reasoning_content_parts) or None,
            reasoning_details=self.reasoning_details_acc.build(),
        )


async def collect_completion(stream_handle: StreamHandle) -> CompletionResult:
    """Consume an async StreamHandle into a single CompletionResult."""
    acc = _CompletionAccumulator()
    async with stream_handle as events:
        async for event in events:
            acc.feed(event)
    return acc.build()
