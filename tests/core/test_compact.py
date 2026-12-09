"""Context compaction, context-window resolution across providers, and token pricing.

Merged from `test_compact.py`, `test_context_resolution.py`, `test_pricing.py`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from conftest import RecordingObserver

import quartz.providers.registry as models
from quartz.core.compact import (
    CLEARED_TOOL_PLACEHOLDER,
    CompactionReason,
    _find_safe_split_index,
    clear_old_tool_results,
    compact_messages,
    estimate_context_tokens,
    estimate_text_tokens,
    message_tokens,
)
from quartz.core.loop import TurnAborted, agent_loop
from quartz.core.pricing import calculate_cost_usd, format_cost_usd, lookup_pricing
from quartz.errors import ContextOverflowError, ProviderError, is_context_overflow
from quartz.providers.openai import ModelDetails, parse_model_detail, parse_model_details
from quartz.providers.registry import (
    DEFAULT_CONTEXT_TOKENS,
    PROVIDERS,
    resolve_context_tokens,
)

# --- from test_compact.py ---

def test_estimate_text_tokens_is_conservative() -> None:
    assert estimate_text_tokens("") == 0
    assert estimate_text_tokens("abcd") == 1
    # Rounds up, never down.
    assert estimate_text_tokens("abcde") == 2


def test_message_tokens_counts_content_tool_calls_and_images() -> None:
    plain = {"role": "user", "content": "x" * 400}
    with_call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"function": {"name": "ipython", "arguments": "y" * 400}}],
    }
    with_image = {
        "role": "user",
        "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}],
    }

    assert message_tokens(plain) > 100
    assert message_tokens(with_call) > 100
    # A base64 image must not be charged by its string length.
    assert message_tokens(with_image) < 2_000


def _tool_loop_turn(steps: int, payload: str = "z" * 2_000) -> list[dict[str, Any]]:
    """One user message followed by an autonomous multi-step tool loop."""
    messages: list[dict[str, Any]] = [{"role": "user", "content": "do the task"}]
    for index in range(steps):
        call_id = f"call_{index}"
        messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": call_id, "function": {"name": "ipython", "arguments": "{}"}}
                ],
            }
        )
        messages.append({"role": "tool", "tool_call_id": call_id, "content": payload})
    return messages


def test_split_works_inside_a_long_tool_loop_with_no_user_message() -> None:
    messages = _tool_loop_turn(steps=20)
    split = _find_safe_split_index(messages, keep_recent_tokens=8_000)

    # Old implementation searched backwards for a `user` message, found only
    # index 0 and returned 0 (treated as "nothing to compact"), so context grew
    # unbounded during long turns.
    assert split > 0, "compaction must be possible inside a tool loop"
    assert 0 < split < len(messages)


def test_split_never_orphans_a_tool_result() -> None:
    messages = _tool_loop_turn(steps=12)
    for budget in range(0, 30_000, 500):
        split = _find_safe_split_index(messages, keep_recent_tokens=budget)
        if split == 0:
            continue
        assert messages[split]["role"] != "tool", f"budget={budget} orphaned a tool result"
        if messages[split]["role"] == "assistant" and messages[split].get("tool_calls"):
            assert messages[split + 1]["role"] == "tool"


def test_split_returns_zero_when_everything_fits() -> None:
    messages = _tool_loop_turn(steps=2)
    assert _find_safe_split_index(messages, keep_recent_tokens=10_000_000) == 0


def test_clear_old_tool_results_only_touches_old_long_outputs() -> None:
    messages = _tool_loop_turn(steps=6, payload="q" * 2_000)
    messages.append({"role": "tool", "tool_call_id": "recent", "content": "short"})
    original = [dict(message) for message in messages]

    cleared_messages, cleared = clear_old_tool_results(messages, keep_recent_tokens=1_000)

    assert cleared > 0
    assert cleared_messages[-1]["content"] == "short"
    # Input is never mutated in place.
    assert messages == original
    placeholders = [
        message for message in cleared_messages if message.get("content") == CLEARED_TOOL_PLACEHOLDER
    ]
    assert len(placeholders) == cleared


def test_clear_old_tool_results_is_a_noop_when_everything_fits() -> None:
    messages = _tool_loop_turn(steps=2)
    cleared_messages, cleared = clear_old_tool_results(messages, keep_recent_tokens=10_000_000)
    assert cleared == 0
    assert cleared_messages is messages


class _ExplodingClient:
    """Fails the test if a summary request is attempted."""

    def __init__(self) -> None:
        self.chat = self
        self.completions = self

    def create(self, **kwargs: Any) -> Any:  # pragma: no cover - must not run
        raise AssertionError("summarizer should not have been called")


class _StubKernel:
    def list_vars(self) -> dict[str, str]:
        return {}

    def drain_events(self) -> list[dict[str, Any]]:
        return []


async def test_compact_reports_nothing_to_do_instead_of_silently_failing() -> None:
    messages = _tool_loop_turn(steps=2)
    result = await compact_messages(
        _ExplodingClient(),  # type: ignore[arg-type]
        "m",
        messages,
        _StubKernel(),  # type: ignore[arg-type]
        keep_recent_tokens=10_000_000,
    )
    assert result.reason is CompactionReason.NOTHING_TO_DO
    assert result.changed is False
    assert result.messages is messages


async def test_compact_clears_tool_results_when_that_is_enough() -> None:
    messages = _tool_loop_turn(steps=8, payload="w" * 3_000)
    tokens_before = estimate_context_tokens(messages)
    result = await compact_messages(
        _ExplodingClient(),  # type: ignore[arg-type]
        "m",
        messages,
        _StubKernel(),  # type: ignore[arg-type]
        budget_tokens=tokens_before - 1,
        keep_recent_tokens=2_000,
    )
    assert result.reason is CompactionReason.CLEARED_TOOL_RESULTS
    assert result.cleared > 0
    assert result.estimated_tokens_after < tokens_before


@pytest.mark.parametrize(
    "body",
    [
        '{"error":{"code":"context_length_exceeded","message":"too long"}}',
        "This model's maximum context length is 128000 tokens.",
        "The input token count (200000) exceeds the maximum number of tokens allowed (128000).",
    ],
)
def test_is_context_overflow_matches_real_provider_bodies(body: str) -> None:
    assert is_context_overflow(400, body) is True


@pytest.mark.parametrize(
    "status,body",
    [
        (400, '{"error":{"message":"Incorrect API key provided"}}'),
        (401, "unauthorized"),
        (400, '{"error":{"message":"invalid token in field x"}}'),
        (429, "context window rate limited"),
    ],
)
def test_is_context_overflow_ignores_unrelated_errors(status: int, body: str) -> None:
    assert is_context_overflow(status, body) is False


def _text_turn_response(text: str) -> Any:
    from quartz.providers.base import CompletionResult, Usage

    return CompletionResult(text=text, tool_calls=[], usage=Usage())


class _OverflowClient:
    """First model call overflows, then everything succeeds."""

    def __init__(self) -> None:
        self.model_calls = 0
        self.summary_calls = 0

    async def complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: Any = None,
        *,
        effort: str | None = None,
    ) -> Any:
        del model, messages, effort
        if tools is None:  # summarizer request
            self.summary_calls += 1
            return _text_turn_response("SUMMARY")
        self.model_calls += 1
        if self.model_calls == 1:
            raise ContextOverflowError(
                "Prompt exceeds the model context window",
                provider="test",
                status_code=400,
                detail="maximum context length is 128000 tokens",
            )
        return _text_turn_response("recovered")


async def test_loop_compacts_and_retries_once_on_context_overflow() -> None:
    client = _OverflowClient()
    messages = _tool_loop_turn(steps=10)
    observer = RecordingObserver()

    answer, updated, _ = await agent_loop(
        client,  # type: ignore[arg-type]
        "m",
        "system",
        messages,
        _StubKernel(),  # type: ignore[arg-type]
        stream=False,
        keep_recent_tokens=4_000,
        observer=observer,
    )

    assert answer == "recovered"
    assert client.model_calls == 2
    assert client.summary_calls == 1
    assert len(observer.compactions) == 1
    assert observer.compactions[0].reason is CompactionReason.SUMMARIZED
    assert updated[0]["content"].startswith("[compaction-summary]")


class _AlwaysOverflowClient:
    async def complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: Any = None,
        *,
        effort: str | None = None,
    ) -> Any:
        del model, messages, effort
        if tools is None:
            return _text_turn_response("SUMMARY")
        raise ContextOverflowError("still too long", provider="test", status_code=400)


async def test_loop_raises_after_a_single_overflow_recovery() -> None:
    with pytest.raises(ContextOverflowError):
        await agent_loop(
            _AlwaysOverflowClient(),  # type: ignore[arg-type]
            "m",
            "system",
            _tool_loop_turn(steps=10),
            _StubKernel(),  # type: ignore[arg-type]
            stream=False,
            keep_recent_tokens=4_000,
        )


def test_provider_error_str_includes_status_and_detail() -> None:
    error = ProviderError("boom", provider="openai", status_code=500, detail="server error")
    assert str(error) == "boom (status 500): server error"
    assert isinstance(error, Exception)


def test_turn_aborted_is_not_a_provider_error() -> None:
    assert not issubclass(TurnAborted, ProviderError)


def test_render_compaction_distinguishes_summary_from_clearing(monkeypatch: Any) -> None:
    import io

    from rich.console import Console

    import quartz.tui.render as ui
    from quartz.core.compact import CompactionReason, CompactionResult
    from quartz.tui.render import BlockPrinter, _render_compaction

    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=200, color_system=None)
    monkeypatch.setattr(ui, "printer", BlockPrinter(test_console))

    _render_compaction(
        CompactionResult(
            messages=[],
            summarized=12,
            kept=8,
            reason=CompactionReason.SUMMARIZED,
            estimated_tokens_before=90_000,
            estimated_tokens_after=30_000,
        )
    )
    _render_compaction(
        CompactionResult(
            messages=[],
            cleared=5,
            reason=CompactionReason.CLEARED_TOOL_RESULTS,
            estimated_tokens_before=60_000,
            estimated_tokens_after=45_000,
        )
    )
    _render_compaction(CompactionResult(messages=[]))  # nothing-to-do renders nothing

    output = buf.getvalue()
    assert "summarized 12 older messages" in output
    assert "cleared 5 stale tool results" in output
    assert "60.0k tokens freed" in output
    assert output.count("· compact ·") == 2


def test_build_summary_messages_uses_pi_structured_prompt_initially() -> None:
    from quartz.core.compact import (
        COMPACT_SYSTEM_PROMPT,
        SUMMARIZATION_PROMPT,
        _build_summary_messages,
    )

    msgs = _build_summary_messages(
        [
            {"role": "user", "content": "Fix the bug in loop.py"},
            {"role": "assistant", "content": "Looking into loop.py now."},
        ],
        focus="keep error traces",
    )

    assert msgs[0] == {"role": "system", "content": COMPACT_SYSTEM_PROMPT}
    assert "ONLY output the structured summary" in msgs[0]["content"]
    user_content = msgs[1]["content"]
    assert SUMMARIZATION_PROMPT in user_content
    assert "<previous-summary>" not in user_content
    assert "Fix the bug in loop.py" in user_content
    assert "Additional focus: keep error traces" in user_content


def test_build_summary_messages_uses_update_prompt_on_subsequent_compaction() -> None:
    from quartz.core.compact import (
        UPDATE_SUMMARIZATION_PROMPT,
        _build_summary_messages,
        format_python_state_notice,
    )

    prior_summary = "## Goal\nUpgrade compaction\n\n## Progress\n### Done\n- [x] Step 1"
    prior_header = {
        "role": "user",
        "content": f"[compaction-summary]\n\n{prior_summary}\n\n{format_python_state_notice(['verify'])}",
    }
    msgs = _build_summary_messages(
        [
            prior_header,
            {"role": "user", "content": "Now finish step 2"},
            {"role": "assistant", "content": "Completed step 2."},
        ],
        focus=None,
    )

    user_content = msgs[1]["content"]
    assert UPDATE_SUMMARIZATION_PROMPT in user_content
    assert f"<previous-summary>\n{prior_summary}\n</previous-summary>" in user_content
    assert "[python-state]" not in user_content
    assert "Now finish step 2" in user_content
    assert "[compaction-summary]" not in user_content


# --- from test_context_resolution.py ---

class _DetailsClient:
    """Fake OpenAI-compatible client exposing list_model_details()."""

    def __init__(self, details: list[Any]) -> None:
        self._details = details

    def list_model_details(self, raw: list[Any] | None = None):
        return list(self._details)


class _ListModelsClient:
    """Fake client exposing only list_models() returning dicts."""

    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def list_models(self) -> list[Any]:
        return list(self._items)


class _RaisingClient:
    def list_model_details(self, raw: list[Any] | None = None):
        raise RuntimeError("network down")


class _StringIdsClient:
    """Client whose list_models returns plain strings (no context info)."""

    def list_models(self) -> list[str]:
        return ["gpt-4.1", "unknown-model"]


def test_parse_model_detail_context_length_openrouter_shape() -> None:
    details = parse_model_detail(
        {"id": "anthropic/claude-sonnet-4", "context_length": 200_000}
    )
    assert details is not None
    assert details.context_length == 200_000


def test_parse_model_detail_context_length_alias_and_types() -> None:
    alias = parse_model_detail({"id": "x", "max_context_tokens": 64000})
    assert alias is not None and alias.context_length == 64_000

    as_str = parse_model_detail({"id": "x", "context_length": "128000"})
    assert as_str is not None and as_str.context_length == 128_000

    as_float = parse_model_detail({"id": "x", "context_length": 256000.0})
    assert as_float is not None and as_float.context_length == 256_000

    absent = parse_model_detail({"id": "x"})
    assert absent is not None and absent.context_length is None

    bad = parse_model_detail({"id": "x", "context_length": "not-a-number"})
    assert bad is not None and bad.context_length is None

    bool_val = parse_model_detail({"id": "x", "context_length": True})
    assert bool_val is not None and bool_val.context_length is None

    zero = parse_model_detail({"id": "x", "context_length": 0})
    assert zero is not None and zero.context_length is None


def test_model_details_default_context_length_none() -> None:
    assert ModelDetails(id="x").context_length is None


def test_resolve_static_table_entries() -> None:
    assert resolve_context_tokens("openai", "gpt-4.1") == 1_047_576
    assert resolve_context_tokens("openai", "gpt-4.1-mini") == 1_047_576
    assert resolve_context_tokens("openai", "o3") == 200_000
    assert resolve_context_tokens("openai", "o4-mini") == 200_000
    assert resolve_context_tokens("openrouter", "anthropic/claude-sonnet-4") == 200_000
    assert resolve_context_tokens("openrouter", "openai/gpt-4.1") == 1_047_576
    assert resolve_context_tokens("openrouter", "google/gemini-2.5-flash") == 1_048_576
    assert resolve_context_tokens("openrouter", "gemini-3.8-flash-medium") == 1_048_576
    assert resolve_context_tokens("openrouter", "gemini-3.8-flash-high") == 1_048_576
    assert resolve_context_tokens("openrouter", "gemini-3.8-flash-low") == 1_048_576
    assert resolve_context_tokens("openrouter", "gemini-3-flash") == 1_048_576
    assert resolve_context_tokens("openrouter", "gemini-2.5-pro") == 1_048_576
    assert resolve_context_tokens("openrouter", "gemini-2.5-flash") == 1_048_576
    assert resolve_context_tokens("deepseek", "deepseek-chat") == 64_000
    assert resolve_context_tokens("deepseek", "deepseek-reasoner") == 64_000
    # Live DeepSeek /models (2026-11-20): deepseek-flash context_window=1048576
    # (DeepSeek-V4.1-Flash); the V3-era 64k fallback made the ctx show 64k.
    assert resolve_context_tokens("deepseek", "deepseek-flash") == 1_048_576
    assert resolve_context_tokens("deepseek", "deepseek-v4-pro") == 1_048_576
    # Namespaced OpenRouter ids (bare ids above are the direct DeepSeek API).
    assert resolve_context_tokens("openrouter", "deepseek/deepseek-chat") == 163_840
    assert resolve_context_tokens("openrouter", "deepseek/deepseek-flash") == 163_840
    assert resolve_context_tokens("openrouter", "meta/muse-ember") == 1_048_576


def test_resolve_provider_default_for_unknown_model() -> None:
    # Unknown model under a known provider -> provider default (128k).
    assert resolve_context_tokens("openai", "some-future-model") ==         PROVIDERS["openai"].default_context_tokens == 128_000
    assert resolve_context_tokens("openrouter", "some-future-model") == 128_000


def test_resolve_unknown_provider_falls_back_to_128k() -> None:
    assert resolve_context_tokens("nope", "also-unknown") == DEFAULT_CONTEXT_TOKENS == 128_000


def test_resolve_discovered_beats_static() -> None:
    client = _DetailsClient(
        [ModelDetails(id="gpt-4.1", context_length=33_333)]
    )
    assert resolve_context_tokens("openai", "gpt-4.1", client) == 33_333


def test_resolve_discovered_for_unknown_model() -> None:
    client = _DetailsClient(
        [ModelDetails(id="some-future-model", context_length=777_777)]
    )
    assert resolve_context_tokens("openai", "some-future-model", client) == 777_777


def test_resolve_discovered_none_falls_through_to_static() -> None:
    client = _DetailsClient([ModelDetails(id="gpt-4.1", context_length=None)])
    assert resolve_context_tokens("openai", "gpt-4.1", client) == 1_047_576

    mismatched = _DetailsClient(
        [ModelDetails(id="other-model", context_length=111_111)]
    )
    assert resolve_context_tokens("openai", "gpt-4.1", mismatched) == 1_047_576


def test_resolve_discovered_dicts_and_list_models_shapes() -> None:
    dict_client = _DetailsClient(
        [{"id": "gpt-4.1", "context_length": 222_222}]
    )
    assert resolve_context_tokens("openai", "gpt-4.1", dict_client) == 222_222

    list_client = _ListModelsClient(
        [{"id": "gpt-4.1", "max_context_tokens": 333_333}]
    )
    assert resolve_context_tokens("openai", "gpt-4.1", list_client) == 333_333


def test_parse_model_detail_context_window_alias() -> None:
    """DeepSeek's direct API spells the field ``context_window``."""
    details = parse_model_detail({"id": "deepseek-flash", "context_window": 1_048_576})
    assert details is not None and details.context_length == 1_048_576


def test_parse_model_detail_context_length_wins_over_context_window() -> None:
    details = parse_model_detail(
        {"id": "x", "context_length": 200_000, "context_window": 1_048_576}
    )
    assert details is not None and details.context_length == 200_000


def test_resolve_discovered_context_window_alias() -> None:
    """End-to-end: DeepSeek /models payload (context_window) must win over static."""
    parsed = parse_model_details([{"id": "deepseek-flash", "context_window": 1_048_576}])
    assert resolve_context_tokens("deepseek", "deepseek-flash", _DetailsClient(parsed)) == 1_048_576

    raw_dicts = _DetailsClient([{"id": "deepseek-v4-pro", "context_window": 1_048_576}])
    assert resolve_context_tokens("deepseek", "deepseek-v4-pro", raw_dicts) == 1_048_576

    list_client = _ListModelsClient([{"id": "deepseek-flash", "context_window": 1_048_576}])
    assert resolve_context_tokens("deepseek", "deepseek-flash", list_client) == 1_048_576


def test_resolve_non_throwing_on_client_errors() -> None:
    # Raising /models fetch -> fall through to static table, never raise.
    assert resolve_context_tokens("openai", "gpt-4.1", _RaisingClient()) == 1_047_576
    assert resolve_context_tokens("openai", "unknown-model", _RaisingClient()) == 128_000
    # Plain-string list_models (no context info) -> static table.
    assert resolve_context_tokens("openai", "gpt-4.1", _StringIdsClient()) == 1_047_576
    # None / garbage clients -> static table.
    assert resolve_context_tokens("openai", "gpt-4.1", None) == 1_047_576
    assert resolve_context_tokens("openai", "gpt-4.1", object()) == 1_047_576


def test_max_context_tokens_env_no_longer_affects_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MAX_CONTEXT_TOKENS is ignored: resolution never reads the env."""
    monkeypatch.setenv("MAX_CONTEXT_TOKENS", "999999999")
    assert resolve_context_tokens("openai", "gpt-4.1") == 1_047_576
    assert resolve_context_tokens("deepseek", "deepseek-flash") == 1_048_576
    assert resolve_context_tokens("openai", "unknown-model") == 128_000
    # Resolution module must not reference the removed env var.
    assert "MAX_CONTEXT_TOKENS" not in Path(models.__file__).read_text(encoding="utf-8")


def test_resolve_context_tokens_mock_client_not_masked_by_cache() -> None:
    """Passing distinct mock clients to resolve_context_tokens must never be masked by cache."""
    first = _DetailsClient([ModelDetails(id="gpt-4.1", context_length=44_444)])
    second = _DetailsClient([ModelDetails(id="gpt-4.1", context_length=55_555)])
    third = _ListModelsClient([{"id": "gpt-4.1", "context_length": 66_666}])
    assert resolve_context_tokens("openai", "gpt-4.1", first) == 44_444
    assert resolve_context_tokens("openai", "gpt-4.1", second) == 55_555
    assert resolve_context_tokens("openai", "gpt-4.1", third) == 66_666


# --- from test_pricing.py ---

def test_google_openrouter_pricing_lookup_and_cost() -> None:
    # gemini-4-hydrogen: $1.50/1M input, $0.075/1M cached, $7.50/1M output
    pricing = lookup_pricing("google/gemini-4-hydrogen")
    assert pricing is not None
    assert pricing.input_per_m == pytest.approx(1.5)
    assert pricing.cached_input_per_m == pytest.approx(0.075)
    assert pricing.output_per_m == pytest.approx(7.5)

    # 1M total input (400k cached, 600k uncached) + 200k output
    cost = calculate_cost_usd(
        "gemini-4-hydrogen",
        input_tokens=1_000_000,
        cached_tokens=400_000,
        output_tokens=200_000,
    )
    expected = 0.6 * 1.5 + 0.4 * 0.075 + 0.2 * 7.5
    assert cost == pytest.approx(expected)


def test_deepseek_peak_pricing_and_legacy_alias() -> None:
    # deepseek-flash peak: $0.30/1M miss, $0.006/1M hit, $1.20/1M output
    cost_flash = calculate_cost_usd(
        "deepseek-flash",
        input_tokens=1_000_000,
        cached_tokens=500_000,
        output_tokens=1_000_000,
    )
    assert cost_flash == pytest.approx(0.5 * 0.30 + 0.5 * 0.006 + 1.0 * 1.20)

    # Legacy alias maps to deepseek-flash pricing
    assert lookup_pricing("deepseek-v4-flash") == lookup_pricing("deepseek-flash")

    # deepseek-v4-pro peak: $1.32/1M miss, $0.044/1M hit, $3.96/1M output
    cost_pro = calculate_cost_usd(
        "deepseek/deepseek-v4-pro",
        input_tokens=1_000_000,
        cached_tokens=0,
        output_tokens=1_000_000,
    )
    assert cost_pro == pytest.approx(1.32 + 3.96)


def test_provider_reported_cost_overrides_local_table() -> None:
    cost = calculate_cost_usd(
        "gemini-4-hydrogen",
        input_tokens=1_000_000,
        output_tokens=500_000,
        provider_cost_usd=0.042,
    )
    assert cost == pytest.approx(0.042)


def test_unknown_model_returns_zero_without_raising() -> None:
    assert lookup_pricing("unknown/nonexistent-model-x") is None
    assert (
        calculate_cost_usd(
            "unknown/nonexistent-model-x",
            input_tokens=10_000,
            output_tokens=5_000,
        )
        == 0.0
    )


def test_negative_and_overflow_cached_tokens_are_clamped() -> None:
    cost = calculate_cost_usd(
        "deepseek-flash",
        input_tokens=100_000,
        cached_tokens=500_000,  # exceeds input_tokens
        output_tokens=-50,
    )
    # All 100k input treated as cached, output clamped to 0
    assert cost == pytest.approx(0.1 * 0.006)


def test_versioned_model_suffix_matches_base_pricing() -> None:
    assert lookup_pricing("gemini-2.5-pro-05-06") == lookup_pricing("gemini-2.5-pro")


def test_format_cost_usd() -> None:
    assert format_cost_usd(0.0) == "$0.00"
    assert format_cost_usd(0.00042) == "$0.0004"
    assert format_cost_usd(0.1234) == "$0.123"
    assert format_cost_usd(1.5) == "$1.50"


def test_turn_usage_tracks_and_roundtrips_cost() -> None:
    from quartz.core.loop import TurnUsage
    from quartz.providers.base import Usage
    from quartz.tui.render import _format_turn_footer

    tu = TurnUsage()
    step = tu.update(
        Usage(input_tokens=1_000_000, output_tokens=200_000, cached_tokens=400_000),
        model="gemini-4-hydrogen",
    )
    expected = 0.6 * 1.5 + 0.4 * 0.075 + 0.2 * 7.5
    assert step == pytest.approx(expected)
    assert tu.total_cost_usd == pytest.approx(expected)

    restored = TurnUsage.from_dict(tu.to_dict())
    assert restored.total_cost_usd == pytest.approx(expected, abs=1e-6)
    assert "$2.43" in _format_turn_footer(restored, 128_000)


def test_openai_parse_usage_extracts_provider_cost() -> None:
    from quartz.providers.openai import _parse_usage

    parsed = _parse_usage(
        {
            "prompt_tokens": 1000,
            "completion_tokens": 250,
            "prompt_tokens_details": {"cached_tokens": 200},
            "cost": 0.0123,
        }
    )
    assert parsed is not None
    assert parsed.cached_tokens == 200
    assert parsed.cost_usd == pytest.approx(0.0123)
