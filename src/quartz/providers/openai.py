"""Lightweight httpx2-backed OpenAI-compatible provider."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, cast

import httpx2

from quartz.errors import ProviderError, parse_retry_after, provider_error
from quartz.media import video_part_to_file_part
from quartz.providers.base import (
    CompletionResult,
    ProviderCapabilities,
    ReasoningContentDelta,
    ReasoningDetailsDelta,
    SSEStreamHandle,
    StreamEvent,
    StreamHandle,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    ToolCallDelta,
    Usage,
    UsageEvent,
)
from quartz.providers.config import resolve_http_timeout
from quartz.providers.http_pool import _schedule_close_on_loop, build_async_http_client, get_shared_async_http_client


@dataclasses.dataclass
class ModelDetails:
    """Per-model capability metadata discovered from a provider's /models endpoint.

    Unknown fields stay ``None`` so callers can fall back to static provider
    presets without guessing.
    """

    id: str
    # OpenCode-style ``type`` (chat/decision/embedding); None when unadvertised.
    type: str | None = None
    supported_efforts: list[str] | None = None
    default_effort: str | None = None
    reasoning_param_supported: bool | None = None
    reasoning_effort_param_supported: bool | None = None
    context_length: int | None = None
    # Normalized input modalities (e.g. {"text", "image", "audio", "video", "file"}),
    # or None when the provider's /models response does not advertise them.
    input_modalities: frozenset[str] | None = None
    # Exact input MIME types when advertised (e.g. OpenCode Go: {"image/png", "video/mp4", "application/pdf"}).
    input_mime_types: frozenset[str] | None = None


def _string_list(value: Any) -> list[str] | None:
    """Return a cleaned list of non-empty strings, or None when unusable/empty."""
    if not isinstance(value, (list, tuple)):
        return None
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out or None


def _parse_input_modalities(raw: dict[str, Any]) -> tuple[frozenset[str] | None, frozenset[str] | None]:
    """Extract normalized ``(input_modalities, input_mime_types)`` from a /models entry.

    Shapes handled:
      * OpenRouter: ``architecture.input_modalities`` (coarse names:
        ``"text"``, ``"image"``, ``"audio"``, ``"video"``, ``"file"``).
      * OpenCode Go: ``modalities.input`` (mix of ``"text"`` and MIME types like
        ``"image/png"``, ``"video/mp4"``, ``"audio/wav"``, ``"application/pdf"``).
    """
    raw_items: list[str] | None = None
    arch = raw.get("architecture")
    if isinstance(arch, dict):
        raw_items = _string_list(arch.get("input_modalities"))
    if raw_items is None:
        modalities = raw.get("modalities")
        if isinstance(modalities, dict):
            raw_items = _string_list(modalities.get("input"))
    if not raw_items:
        return None, None

    coarse: set[str] = set()
    mimes: set[str] = set()
    for item in raw_items:
        lowered = item.lower()
        if "/" in lowered:
            mimes.add(lowered)
            if lowered.startswith("image/"):
                coarse.add("image")
            elif lowered.startswith("audio/"):
                coarse.add("audio")
            elif lowered.startswith("video/"):
                coarse.add("video")
            else:
                coarse.add("file")
        elif lowered in ("text", "image", "audio", "video", "file"):
            coarse.add(lowered)
    return (frozenset(coarse) if coarse else None), (frozenset(mimes) if mimes else None)


def parse_model_detail(raw: Any) -> ModelDetails | None:
    """Parse one /models entry into ModelDetails across known provider shapes.

    Shapes handled:
      * OpenRouter: ``reasoning: {supported_efforts, default_effort}`` plus
        ``supported_parameters`` (which reasoning keys the model accepts).
      * DeepSeek: ``effort: {supported_levels, default_level}``.
      * OpenCode: ``capabilities.reasoning.effort`` (the levels themselves) and
        ``limit.context`` (window) — no default level is advertised.
    Unknown shapes keep the ``None`` fields.
    """
    if not isinstance(raw, dict):
        return None
    model_id = raw.get("id")
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    details = ModelDetails(id=model_id.strip())
    kind = raw.get("type")
    if isinstance(kind, str) and kind.strip():
        details.type = kind.strip().lower()

    reasoning = raw.get("reasoning")
    if isinstance(reasoning, dict):
        details.supported_efforts = _string_list(reasoning.get("supported_efforts"))
        default_effort = reasoning.get("default_effort")
        if isinstance(default_effort, str) and default_effort.strip():
            details.default_effort = default_effort.strip()

    if details.supported_efforts is None:
        effort_meta = raw.get("effort")
        if isinstance(effort_meta, dict):
            details.supported_efforts = _string_list(effort_meta.get("supported_levels"))
            default_level = effort_meta.get("default_level")
            if isinstance(default_level, str) and default_level.strip():
                details.default_effort = default_level.strip()

    capabilities = raw.get("capabilities")
    if details.supported_efforts is None and isinstance(capabilities, dict):
        reasoning_caps = capabilities.get("reasoning")
        if isinstance(reasoning_caps, dict):
            details.supported_efforts = _string_list(reasoning_caps.get("effort"))

    ctx_raw = raw.get("context_length")
    if ctx_raw is None:
        ctx_raw = raw.get("max_context_tokens")
    if ctx_raw is None:
        # DeepSeek's direct API spells it ``context_window`` (verified
        # 2026-11-20: deepseek-flash = 1048576) instead of ``context_length``.
        ctx_raw = raw.get("context_window")
    if ctx_raw is None:
        # OpenCode nests the window under ``limit.context`` (verified 2026-12-06
        # against https://opencode.ai/inference/go/v1/models).
        limit_meta = raw.get("limit")
        if isinstance(limit_meta, dict):
            ctx_raw = limit_meta.get("context")
    if isinstance(ctx_raw, bool):
        ctx_raw = None
    elif isinstance(ctx_raw, int) and ctx_raw > 0:
        details.context_length = ctx_raw
    elif isinstance(ctx_raw, float) and ctx_raw > 0:
        details.context_length = int(ctx_raw)
    elif isinstance(ctx_raw, str) and ctx_raw.strip():
        try:
            parsed = int(ctx_raw.strip())
        except ValueError:
            parsed = 0
        if parsed > 0:
            details.context_length = parsed

    params = _string_list(raw.get("supported_parameters"))
    if params is not None:
        details.reasoning_param_supported = "reasoning" in params
        details.reasoning_effort_param_supported = "reasoning_effort" in params

    details.input_modalities, details.input_mime_types = _parse_input_modalities(raw)

    return details


def parse_model_details(items: Any) -> list[ModelDetails]:
    """Parse a /models payload list into ModelDetails, skipping unusable entries."""
    if not isinstance(items, (list, tuple)):
        return []
    out: list[ModelDetails] = []
    seen: set[str] = set()
    for item in items:
        details = parse_model_detail(item)
        if details is None or details.id in seen:
            continue
        seen.add(details.id)
        out.append(details)
    return out


def _parse_usage(raw: Any) -> Usage | None:
    if not isinstance(raw, dict):
        return None
    details = raw.get("prompt_tokens_details")
    cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
    if not cached:
        # Direct DeepSeek API reports prefix-cache hits as a top-level
        # ``prompt_cache_hit_tokens`` (prompt_tokens = hit + miss). OpenRouter
        # normalizes to ``prompt_tokens_details.cached_tokens``, so this is
        # only a fallback for the direct-DeepSeek shape.
        cached = int(raw.get("prompt_cache_hit_tokens") or 0)
    raw_cost = raw.get("cost")
    cost_usd: float | None = None
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
        cost_usd = float(raw_cost)
    return Usage(
        input_tokens=int(raw.get("prompt_tokens") or 0),
        output_tokens=int(raw.get("completion_tokens") or 0),
        cached_tokens=cached,
        cost_usd=cost_usd,
    )


def _openai_events(payload: dict[str, Any]) -> Iterator[StreamEvent]:
    """Parse one OpenAI-compatible SSE payload into unified StreamEvents."""
    usage = _parse_usage(payload.get("usage"))
    if usage is not None:
        yield UsageEvent(usage=usage)

    raw_choices = payload.get("choices") or []
    if not raw_choices:
        return
    raw_delta = raw_choices[0].get("delta") or {}

    reasoning_content = raw_delta.get("reasoning_content")
    if isinstance(reasoning_content, str) and reasoning_content:
        yield ReasoningContentDelta(text=reasoning_content)

    reasoning = (
        reasoning_content if (isinstance(reasoning_content, str) and reasoning_content) else raw_delta.get("reasoning")
    )
    if isinstance(reasoning, str) and reasoning:
        yield ThinkingDelta(text=reasoning)

    # OpenRouter may stream summaries only via reasoning_details
    # (e.g. muse-ember with tools); surface them as thinking too, and
    # emit raw reasoning_details deltas so assistant messages preserve them.
    details = raw_delta.get("reasoning_details")
    if isinstance(details, list):
        valid_details = [d for d in details if isinstance(d, dict)]
        if valid_details:
            yield ReasoningDetailsDelta(details=valid_details, owned=True)
        for detail in valid_details:
            if detail.get("type") != "reasoning.summary":
                continue
            summary = detail.get("summary")
            if isinstance(summary, str) and summary:
                yield ThinkingDelta(text=summary)

    text = raw_delta.get("content")
    if isinstance(text, str) and text:
        yield TextDelta(text=text)

    for tc in raw_delta.get("tool_calls") or []:
        fn = tc.get("function") or {}
        sig = tc.get("thought_signature")
        meta = {"thought_signature": str(sig)} if sig else {}
        yield ToolCallDelta(
            index=int(tc.get("index", 0)),
            id=str(tc["id"]) if tc.get("id") else None,
            name=str(fn["name"]) if fn.get("name") else None,
            arguments_delta=str(fn.get("arguments") or ""),
            meta=meta,
        )


def _parse_completion_payload(payload: dict[str, Any]) -> CompletionResult:
    """Parse a non-streaming OpenAI chat-completions JSON response."""
    usage = _parse_usage(payload.get("usage")) or Usage()
    raw_choices = payload.get("choices") or []
    text = ""
    tool_calls: list[ToolCall] = []
    reasoning_content: str | None = None
    reasoning_details: list[dict[str, Any]] | None = None
    if raw_choices:
        raw_msg = raw_choices[0].get("message") or {}
        text = str(raw_msg.get("content") or "")
        raw_rc = raw_msg.get("reasoning_content")
        if isinstance(raw_rc, str) and raw_rc:
            reasoning_content = raw_rc
        raw_rd = raw_msg.get("reasoning_details")
        if isinstance(raw_rd, list):
            cleaned_rd = [d for d in raw_rd if isinstance(d, dict)]
            if cleaned_rd:
                reasoning_details = cleaned_rd
        for tc in raw_msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            sig = tc.get("thought_signature")
            meta = {"thought_signature": str(sig)} if sig else {}
            tool_calls.append(
                ToolCall(
                    id=str(tc.get("id") or ""),
                    name=str(fn.get("name") or ""),
                    arguments=str(fn.get("arguments") or ""),
                    meta=meta,
                )
            )
    return CompletionResult(
        text=text,
        tool_calls=tool_calls,
        usage=usage,
        reasoning_content=reasoning_content,
        reasoning_details=reasoning_details,
    )


def _body_has_video_url(body: dict[str, Any]) -> bool:
    for msg in body.get("messages") or ():
        if not isinstance(msg, Mapping):
            continue
        content = msg.get("content")
        if isinstance(content, list) and any(isinstance(p, Mapping) and p.get("type") == "video_url" for p in content):
            return True
    return False


class OpenAIProvider:
    """OpenAI-compatible LLMProvider backed by persistent httpx2.AsyncClient."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str | None = None,
        timeout: httpx2.Timeout | float | None = None,
        capabilities: ProviderCapabilities | None = None,
        async_http_client: httpx2.AsyncClient | None = None,
        shared_http: bool = False,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        self.api_key = api_key
        self.base_url = (base_url or "https://api.openai.com/v1").rstrip("/")
        self._extra_headers: dict[str, str] = dict(extra_headers or {})
        self._timeout = timeout or resolve_http_timeout()
        self._shared_http = shared_http
        self._async_client: httpx2.AsyncClient | None = async_http_client
        self._async_loop: asyncio.AbstractEventLoop | None = None
        self._owns_async_http = async_http_client is None and not shared_http
        self.capabilities = capabilities or ProviderCapabilities()

    def _get_async_http(self) -> httpx2.AsyncClient:
        if self._shared_http:
            client = get_shared_async_http_client(self._timeout)
            self._async_client = client
            return client
        loop = asyncio.get_running_loop()
        client = self._async_client
        # An AsyncClient's pooled connections belong to the loop that opened them.
        # Reusing it from another loop (e.g. the exit hook's own asyncio.run after
        # the TUI loop closed) fails on the stale transport with "Event loop is
        # closed", so drop it and build one for the current loop instead.
        if (
            client is None
            or getattr(client, "is_closed", False)
            or (self._async_loop is not None and self._async_loop is not loop)
        ):
            old_client = client
            old_loop = self._async_loop
            old_owned = self._owns_async_http
            client = build_async_http_client(self._timeout)
            self._async_client = client
            self._owns_async_http = True
            if (
                old_client is not None
                and old_owned
                and not getattr(old_client, "is_closed", False)
                and old_loop is not None
                and old_loop.is_running()
                and not old_loop.is_closed()
            ):
                with contextlib.suppress(RuntimeError):
                    old_loop.call_soon_threadsafe(_schedule_close_on_loop, old_loop, old_client)
        self._async_loop = loop
        return client

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            **self._extra_headers,
        }

    def _prepare_messages(self, messages: Sequence[Mapping[str, Any]]) -> Sequence[Mapping[str, Any]]:
        rewrite_video = self.capabilities.video_as_file
        if not rewrite_video and getattr(messages, "_quartz_wire_clean", False):
            return messages
        rewritten: list[Mapping[str, Any]] | None = None
        for idx, msg in enumerate(messages):
            has_display_reasoning = "reasoning" in msg
            has_video = False
            content: Any = None
            if rewrite_video:
                content = msg.get("content")
                has_video = isinstance(content, list) and any(
                    isinstance(p, Mapping) and p.get("type") == "video_url" for p in content
                )
            if not has_display_reasoning and not has_video:
                if rewritten is not None:
                    rewritten.append(msg)
                continue
            if rewritten is None:
                rewritten = list(messages[:idx])
            cleaned = dict(msg)
            cleaned.pop("reasoning", None)
            if has_video and isinstance(content, list):
                cleaned["content"] = [
                    video_part_to_file_part(p) if isinstance(p, Mapping) and p.get("type") == "video_url" else p
                    for p in content
                ]
            rewritten.append(cleaned)
        return rewritten if rewritten is not None else messages

    def _build_body(
        self,
        *,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None,
        stream: bool,
        effort: str | None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model,
            "messages": self._prepare_messages(messages),
            "stream": stream,
        }
        if tools is not None:
            body["tools"] = tools
        if stream and self.capabilities.stream_options:
            body["stream_options"] = {"include_usage": True}
        if effort and self.capabilities.reasoning_effort:
            body["reasoning_effort"] = effort
        return body

    def _maybe_downgrade_capabilities(self, status_code: int, err_text: str, body: dict[str, Any]) -> bool:
        if status_code != 400:
            return False
        lowered = err_text.lower()
        changed = False
        if "stream_options" in lowered and "stream_options" in body:
            self.capabilities = dataclasses.replace(self.capabilities, stream_options=False)
            changed = True
        if "reasoning_effort" in lowered and "reasoning_effort" in body:
            self.capabilities = dataclasses.replace(self.capabilities, reasoning_effort=False)
            changed = True
        if "video_url" in lowered and not self.capabilities.video_as_file and _body_has_video_url(body):
            self.capabilities = dataclasses.replace(self.capabilities, video_as_file=True)
            changed = True
        return changed

    async def stream(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
        *,
        effort: str | None = None,
    ) -> StreamHandle:
        url = f"{self.base_url}/chat/completions"
        headers = self._headers()
        client = self._get_async_http()
        for _ in range(4):
            body = self._build_body(
                model=model,
                messages=messages,
                tools=tools,
                stream=True,
                effort=effort,
            )
            ctx = client.stream("POST", url, json=body, headers=headers)
            try:
                resp = await ctx.__aenter__()
            except httpx2.HTTPError as exc:
                raise ProviderError(f"{self.base_url} request failed: {exc}") from exc
            if resp.status_code < 400:
                return SSEStreamHandle(ctx, resp, provider=self.base_url, parse=_openai_events)
            try:
                err_bytes = await resp.aread()
                err_text = err_bytes.decode("utf-8", errors="replace")
            finally:
                await ctx.__aexit__(None, None, None)
            if self._maybe_downgrade_capabilities(resp.status_code, err_text, body):
                continue
            raise provider_error(
                self.base_url,
                resp.status_code,
                err_text,
                retry_after=parse_retry_after(getattr(resp, "headers", None)),
            )
        raise ProviderError(f"{self.base_url} request failed after capability downgrade retries")

    async def complete(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
        *,
        effort: str | None = None,
    ) -> CompletionResult:
        url = f"{self.base_url}/chat/completions"
        headers = self._headers()
        client = self._get_async_http()
        resp = None
        last_err_text = ""
        for _ in range(4):
            body = self._build_body(
                model=model,
                messages=messages,
                tools=tools,
                stream=False,
                effort=effort,
            )
            try:
                resp = await client.post(url, json=body, headers=headers)
            except httpx2.HTTPError as exc:
                raise ProviderError(f"{self.base_url} request failed: {exc}") from exc
            if resp.status_code < 400:
                break
            last_err_text = resp.text
            if self._maybe_downgrade_capabilities(resp.status_code, last_err_text, body):
                continue
            raise provider_error(
                self.base_url,
                resp.status_code,
                last_err_text,
                retry_after=parse_retry_after(getattr(resp, "headers", None)),
            )

        assert resp is not None
        if resp.status_code >= 400:
            raise provider_error(
                self.base_url,
                resp.status_code,
                last_err_text or resp.text,
                retry_after=parse_retry_after(getattr(resp, "headers", None)),
            )
        try:
            payload = resp.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise ProviderError(f"{self.base_url} returned invalid JSON: {exc}") from exc
        return _parse_completion_payload(payload)

    def _fetch_raw_models(self) -> list[Any]:
        url = f"{self.base_url}/models"
        with httpx2.Client(timeout=self._timeout) as client:
            resp = client.get(url, headers=self._headers())
        if resp.status_code >= 400:
            raise provider_error(
                self.base_url,
                resp.status_code,
                resp.text,
                retry_after=parse_retry_after(getattr(resp, "headers", None)),
            )
        payload = resp.json()
        raw_data = payload.get("data") if isinstance(payload, dict) else payload
        return list(raw_data) if isinstance(raw_data, list) else []

    def list_models(self) -> list[str]:
        return [details.id for details in self.list_model_details()]

    def list_model_details(self, raw: list[Any] | None = None) -> list[ModelDetails]:
        """Return per-model capability metadata (effort levels, reasoning params).

        ``raw`` accepts an already-fetched /models payload for offline parsing;
        when omitted the endpoint is queried.
        """
        items = self._fetch_raw_models() if raw is None else raw
        return parse_model_details(items)

    async def aclose(self) -> None:
        client = self._async_client
        self._async_client = None
        self._async_loop = None
        if client is not None and self._owns_async_http:
            aclose_fn = getattr(client, "aclose", None)
            if callable(aclose_fn):
                await cast(Any, aclose_fn)()
