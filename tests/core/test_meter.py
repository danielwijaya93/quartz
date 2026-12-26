"""Tests for the model-facing per-turn harness meter (`--no-meter` / default on)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from quartz.bootstrap import BootstrapOptions, build_runtime
from quartz.cli.app import _bootstrap_options, _build_arg_parser
from quartz.core.loop import agent_loop
from quartz.core.meter import METER_PROMPT_NOTE, format_meter, is_meter_text
from quartz.core.prompt import build_system_prompt
from quartz.kernel.base import CellResult
from quartz.providers.base import CompletionResult, ToolCall, Usage


def test_format_meter_with_known_cost() -> None:
    line = format_meter(
        step=3,
        context_tokens=1_000,
        max_context_tokens=500_000,
        total_input_tokens=12_345,
        total_cached_tokens=9_000,
        total_output_tokens=512,
        total_cost_usd=0.42,
    )
    assert line == (
        "[harness] step 3 | context 1,000 / 500,000 tokens | total in 12,345 (cached 9,000) out 512 | $0.420"
    )
    assert is_meter_text(line)


def test_format_meter_omits_cost_when_unknown() -> None:
    line = format_meter(
        step=1,
        context_tokens=2_500,
        max_context_tokens=128_000,
        total_input_tokens=2_500,
        total_cached_tokens=0,
        total_output_tokens=100,
        total_cost_usd=None,
    )
    assert "$" not in line
    assert line == ("[harness] step 1 | context 2,500 / 128,000 tokens | total in 2,500 (cached 0) out 100")


def test_format_meter_without_context_window() -> None:
    line = format_meter(
        step=2,
        context_tokens=500,
        max_context_tokens=0,
        total_input_tokens=1_000,
        total_cached_tokens=500,
        total_output_tokens=50,
        total_cost_usd=1.25,
    )
    assert "context 500 tokens |" in line
    assert "$1.25" in line
    assert "elapsed" not in line


def test_system_prompt_meter_toggle(tmp_path: Path) -> None:
    prompt_on = build_system_prompt(tmp_path, global_helpers_path=Path("/nonexistent"), meter=True)
    prompt_off = build_system_prompt(tmp_path, global_helpers_path=Path("/nonexistent"), meter=False)
    assert METER_PROMPT_NOTE in prompt_on
    assert METER_PROMPT_NOTE not in prompt_off


def test_cli_no_meter_flag() -> None:
    parser = _build_arg_parser()
    default_args = parser.parse_args([])
    assert default_args.meter is True
    assert _bootstrap_options(default_args).meter is True

    off_args = parser.parse_args(["--no-meter"])
    assert off_args.meter is False
    assert _bootstrap_options(off_args).meter is False


class _StubKernel:
    def __init__(self, cwd: Path | None = None) -> None:
        self.cwd = cwd

    def start(self) -> None:
        pass

    def configure(self, **_kwargs: Any) -> None:
        pass

    def close(self) -> None:
        pass

    def interrupt(self) -> None:
        pass

    def drain_events(self) -> list[dict[str, Any]]:
        return []

    async def exec_cell(self, code: str, *, timeout: float | None = None) -> CellResult:
        return CellResult(ok=True, stdout=f"ran:{code}", stderr="", result=None)


class _ScriptedProvider:
    def __init__(self, responses: list[CompletionResult]) -> None:
        self._responses = list(responses)
        self.seen_messages: list[list[dict[str, Any]]] = []

    async def complete(
        self,
        *,
        model: str,
        messages: Any,
        tools: Any = None,
        effort: str | None = None,
    ) -> CompletionResult:
        self.seen_messages.append([dict(m) for m in messages])
        return self._responses.pop(0)

    async def stream(self, **_kwargs: Any) -> Any:
        raise NotImplementedError


@pytest.mark.asyncio
async def test_agent_loop_appends_meter_by_default_and_omits_unknown_cost() -> None:
    provider = _ScriptedProvider(
        [
            CompletionResult(
                text="",
                tool_calls=[ToolCall(id="tc1", name="ipython", arguments='{"code": "1+1"}')],
                usage=Usage(input_tokens=1_000, output_tokens=100, cached_tokens=400),
            ),
            CompletionResult(
                text="",
                tool_calls=[ToolCall(id="tc2", name="ipython", arguments='{"code": "2+2"}')],
                usage=Usage(input_tokens=1_500, output_tokens=150, cached_tokens=900),
            ),
            CompletionResult(
                text="done",
                usage=Usage(input_tokens=2_000, output_tokens=50, cached_tokens=1_400),
            ),
        ]
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
    answer, updated, _ = await agent_loop(
        provider,  # type: ignore[arg-type]
        "deepseek-flash",
        "sys",
        messages,
        _StubKernel(),  # type: ignore[arg-type]
        max_context_tokens=128_000,
        stream=False,
    )
    assert answer == "done"
    # Transient meter is sent to the provider without bloating persisted messages.
    persisted_meters = [
        m["content"]
        for m in updated
        if m.get("role") == "user" and isinstance(m.get("content"), str) and is_meter_text(m["content"])
    ]
    assert persisted_meters == []
    meter_1 = str(provider.seen_messages[1][-1]["content"])
    meter_2 = str(provider.seen_messages[2][-1]["content"])
    assert meter_1.startswith("[harness] step 1 | context ")
    assert "/ 128,000 tokens | total in 1,000 (cached 400) out 100 | $" in meter_1
    assert meter_2.startswith("[harness] step 2 | context ")
    assert "/ 128,000 tokens | total in 2,500 (cached 1,300) out 250 | $" in meter_2
    # Step 1 meter is not carried forward into step 3's prompt
    assert not any(m.get("content") == meter_1 for m in provider.seen_messages[2])


@pytest.mark.asyncio
async def test_agent_loop_meter_disabled() -> None:
    provider = _ScriptedProvider(
        [
            CompletionResult(
                text="",
                tool_calls=[ToolCall(id="tc1", name="ipython", arguments='{"code": "1+1"}')],
                usage=Usage(input_tokens=1_000, output_tokens=100, cached_tokens=400),
            ),
            CompletionResult(
                text="done",
                usage=Usage(input_tokens=1_200, output_tokens=50, cached_tokens=900),
            ),
        ]
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
    answer, updated, _ = await agent_loop(
        provider,  # type: ignore[arg-type]
        "deepseek-flash",
        "sys",
        messages,
        _StubKernel(),  # type: ignore[arg-type]
        max_context_tokens=128_000,
        stream=False,
        meter=False,
    )
    assert answer == "done"
    assert not any(isinstance(m.get("content"), str) and is_meter_text(m["content"]) for m in updated)


@pytest.mark.asyncio
async def test_agent_loop_meter_omits_cost_for_unknown_model() -> None:
    provider = _ScriptedProvider(
        [
            CompletionResult(
                text="",
                tool_calls=[ToolCall(id="tc1", name="ipython", arguments='{"code": "1+1"}')],
                usage=Usage(input_tokens=1_000, output_tokens=100, cached_tokens=0),
            ),
            CompletionResult(text="done"),
        ]
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
    await agent_loop(
        provider,  # type: ignore[arg-type]
        "custom-unknown-model",
        "sys",
        messages,
        _StubKernel(),  # type: ignore[arg-type]
        max_context_tokens=64_000,
        stream=False,
        meter=True,
    )
    meter_1 = str(provider.seen_messages[1][-1]["content"])
    assert is_meter_text(meter_1)
    assert "$" not in meter_1
    assert not any(
        m.get("role") == "user" and isinstance(m.get("content"), str) and is_meter_text(m["content"]) for m in messages
    )


def test_bootstrap_propagates_meter_flag(tmp_path: Path) -> None:
    rt, _ = build_runtime(
        BootstrapOptions(
            cwd=tmp_path,
            headless=True,
            meter=False,
            client_factory=lambda: (_ScriptedProvider([]), "deepseek", "deepseek-flash", "high", 128_000),
            kernel_factory=_StubKernel,
        )
    )
    try:
        assert rt.meter is False
        assert METER_PROMPT_NOTE not in rt.system_prompt
    finally:
        rt.kernel.close()
