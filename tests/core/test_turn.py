"""Interactive turn runner and turn-observer event ordering.

Merged from `test_turn.py`, `test_turn_observer.py`.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import FakeStream, RecordingObserver

import quartz.core.turn as turn
from quartz.core import loop as loop_mod
from quartz.core import loop_model
from quartz.core.compact import CompactionReason, CompactionResult
from quartz.core.events import NO_OBSERVER, TurnObserver
from quartz.core.loop import TurnAborted, TurnUsage, agent_loop
from quartz.core.runtime import AgentRuntime
from quartz.core.turn import TurnStatus, TurnView, run_interactive_turn
from quartz.kernel.client import CellResult
from quartz.providers.base import TextDelta, ToolCallDelta, Usage, UsageEvent

# --- from test_turn.py ---

class _View(TurnView):
    """Records the turn-level hooks; `streamed` presets the "text arrived" flag."""

    def __init__(self, *, streamed: bool = False) -> None:
        super().__init__()
        self.calls: list[str] = []
        self.streamed_any = [streamed]

    def reset(self) -> None:
        self.calls.append("reset")

    def finish(self) -> None:
        self.calls.append("finish")

    def show_final(self, answer: str) -> None:
        self.calls.append(f"final:{answer}")


class _Session:
    """Stands in for `Session`, recording each persist step in order."""

    def __init__(self) -> None:
        self.steps: list[str] = []
        self.cell_meta: dict[str, dict[str, Any]] = {}

    def save_messages(self, messages: list[dict[str, Any]], *, compacted: bool = False) -> None:
        self.steps.append("messages")

    def save_ui_meta(self) -> None:
        self.steps.append("ui_meta")

    def record_cell_meta(self, tool_call_id: str, *, ok: bool, duration_s: float) -> None:
        self.cell_meta[tool_call_id] = {"ok": ok, "duration_s": duration_s}


def _runtime(tmp_path: Path, interrupts: list[str]) -> AgentRuntime:
    return AgentRuntime(
        cwd=tmp_path,
        kernel=SimpleNamespace(interrupt=lambda: interrupts.append("interrupt"), dirty=False),  # type: ignore[arg-type]
        client=object(),  # type: ignore[arg-type]
        provider_name="test",
        model="test-model",
        effort="",
        system_prompt="sys",
        active_session=_Session(),  # type: ignore[arg-type]
        messages=[{"role": "user", "content": "hi"}],
        usage_stats=TurnUsage(),
        max_context_tokens=1000,
        compact_reserve_tokens=100,
        keep_recent_tokens=100,
        verbose=False,
        plain_output=True,
        headless=True,
    )


def _script_loop(
    monkeypatch: pytest.MonkeyPatch,
    *,
    answer: str = "answer",
    tokens: int = 5,
    messages: list[dict[str, Any]] | None = None,
    raises: BaseException | None = None,
) -> None:
    async def _loop(*args: Any, **kwargs: Any) -> tuple[str, list[dict[str, Any]], int]:
        assert isinstance(kwargs["observer"], TurnView)  # the port doubles as the view
        if raises is not None:
            raise raises
        return answer, messages or [], tokens

    monkeypatch.setattr(turn, "agent_loop", _loop)


async def test_successful_turn_persists_once_and_advances_the_counters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupts: list[str] = []
    rt = _runtime(tmp_path, interrupts)
    view = _View()
    updated = [{"role": "assistant", "content": "answer"}]
    _script_loop(monkeypatch, messages=updated, tokens=7)

    outcome = await run_interactive_turn(rt, view)

    assert outcome.status is TurnStatus.OK
    assert (outcome.tokens, outcome.error) == (7, None)
    assert rt.messages is updated
    assert (rt.turn_count, rt.total_elapsed_s > 0) == (1, True)
    assert rt.active_session.steps == ["messages", "ui_meta"]  # one persist()
    assert view.calls == ["reset", "finish", "final:answer"]
    assert interrupts == []


async def test_progress_cadence_is_read_fresh_for_every_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/settings progress takes effect on the next turn, not only a new session.

    A session often changes pace partway through -- lots of back-and-forth first,
    then long unattended stretches -- so the cadence has to follow the user within
    one session. Each turn reads the live runtime value rather than a cadence
    captured once at startup.
    """
    seen: list[int] = []

    async def _loop(*args: Any, **kwargs: Any) -> tuple[str, list[dict[str, Any]], int]:
        seen.append(kwargs["progress_every"])
        return "answer", [], 1

    monkeypatch.setattr(turn, "agent_loop", _loop)
    rt = _runtime(tmp_path, [])
    rt.progress_every = 3

    await run_interactive_turn(rt, _View())
    rt.progress_every = 15  # the work phase begins mid-session
    await run_interactive_turn(rt, _View())

    assert seen == [3, 15]


async def test_streamed_answer_is_not_rendered_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _runtime(tmp_path, [])
    view = _View(streamed=True)
    _script_loop(monkeypatch)

    await run_interactive_turn(rt, view)

    assert view.calls == ["reset", "finish"]


async def test_aborted_turn_interrupts_and_persists_before_reporting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupts: list[str] = []
    rt = _runtime(tmp_path, interrupts)
    view = _View()
    _script_loop(monkeypatch, raises=TurnAborted())

    outcome = await run_interactive_turn(rt, view)

    assert outcome.status is TurnStatus.ABORTED
    assert interrupts == ["interrupt"]
    assert rt.active_session.steps == ["messages", "ui_meta"]
    assert rt.turn_count == 0
    assert view.calls == ["reset", "finish"]


async def test_interrupted_turn_interrupts_without_persisting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupts: list[str] = []
    rt = _runtime(tmp_path, interrupts)
    _script_loop(monkeypatch, raises=KeyboardInterrupt())

    outcome = await run_interactive_turn(rt, _View())

    assert outcome.status is TurnStatus.INTERRUPTED
    assert interrupts == ["interrupt"]
    assert rt.active_session.steps == []
    assert rt.turn_count == 0


async def test_failed_turn_persists_nothing_and_reports_the_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupts: list[str] = []
    rt = _runtime(tmp_path, interrupts)
    _script_loop(monkeypatch, raises=ValueError("boom"))

    outcome = await run_interactive_turn(rt, _View())

    assert outcome.status is TurnStatus.ERROR
    assert str(outcome.error) == "boom"
    assert rt.active_session.steps == []
    assert rt.turn_count == 0
    assert interrupts == []


async def test_turn_records_cell_metadata_for_the_tool_calls_it_produced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _runtime(tmp_path, [])
    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "tc_1", "function": {"name": "ipython", "arguments": "{}"}}],
        },
    ]

    async def _loop(*args: Any, **kwargs: Any) -> tuple[str, list[dict[str, Any]], int]:
        cell = SimpleNamespace(ok=True)
        rt.cell_history.append(("1 + 1", cell, 0.25))
        return "", messages, 3

    monkeypatch.setattr(turn, "agent_loop", _loop)

    await run_interactive_turn(rt, _View())

    assert rt.active_session.cell_meta == {"tc_1": {"ok": True, "duration_s": 0.25}}


def _snapshot_runtime(tmp_path: Path, manifest: dict[str, Any]) -> AgentRuntime:
    """A non-headless runtime whose kernel reports a given snapshot manifest."""

    class _Kernel:
        dirty = True

        def snapshot(self, _path: Path) -> dict[str, Any]:
            return manifest

    class _SnapSession(_Session):
        def save_kernel(self, _kernel: Any) -> dict[str, Any]:
            return manifest

    return AgentRuntime(
        cwd=tmp_path,
        kernel=_Kernel(),  # type: ignore[arg-type]
        client=object(),  # type: ignore[arg-type]
        provider_name="test",
        model="test-model",
        effort="",
        system_prompt="sys",
        active_session=_SnapSession(),  # type: ignore[arg-type]
        messages=[{"role": "user", "content": "hi"}],
        usage_stats=TurnUsage(),
        max_context_tokens=1000,
        compact_reserve_tokens=100,
        keep_recent_tokens=100,
        verbose=False,
        plain_output=True,
        headless=False,
    )


async def test_failed_turn_restores_in_memory_messages_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _runtime(tmp_path, [])

    async def _mutating_failing_loop(*args: Any, **kwargs: Any) -> tuple[str, list[dict[str, Any]], int]:
        rt.messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "tc_1", "type": "function", "function": {"name": "ipython", "arguments": "{}"}}],
            }
        )
        raise RuntimeError("kernel boom")

    monkeypatch.setattr(turn, "agent_loop", _mutating_failing_loop)
    outcome = await run_interactive_turn(rt, _View())

    assert outcome.status is TurnStatus.ERROR
    assert rt.messages == [{"role": "user", "content": "hi"}]


@pytest.mark.asyncio
async def test_run_interactive_turn_tracks_completion_tokens_delta(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rt = _runtime(tmp_path, [])
    rt.usage_stats.total_completion_tokens = 100

    async def _loop_with_usage(*args: Any, **kwargs: Any) -> tuple[str, list[dict[str, Any]], int]:
        kwargs["usage_stats"].total_completion_tokens += 240
        return "done", [*rt.messages, {"role": "assistant", "content": "done"}], 1500

    monkeypatch.setattr(turn, "agent_loop", _loop_with_usage)
    outcome = await run_interactive_turn(rt, _View())

    assert outcome.status is TurnStatus.OK
    assert outcome.tokens == 1500
    assert outcome.completion_tokens == 240


# --- from test_turn_observer.py ---
HOOKS = (
    "on_status",
    "on_text_delta",
    "on_thinking_delta",
    "on_tool_call",
    "on_tool_result",
    "on_compaction",
    "on_bash_notice",
    "on_steering",
    "on_todo",
)


class _ScriptedClient:
    """Streams a text chunk plus one ``ipython`` call, then a final text answer."""

    def __init__(self) -> None:
        self.call_count = 0

    async def stream(self, model, messages, tools=None, *, effort=None):
        del model, messages, tools, effort
        self.call_count += 1
        usage = Usage(input_tokens=120, output_tokens=30)
        if self.call_count == 1:
            return FakeStream(
                [
                    TextDelta(text="Checking..."),
                    ToolCallDelta(index=0, id="tc-1", name="ipython", arguments_delta='{"code": "6 * 7"}'),
                    UsageEvent(usage=usage),
                ]
            )
        return FakeStream([TextDelta(text="The answer is 42."), UsageEvent(usage=usage)])


class _StubKernel:
    """Stands in for KernelClient: no background events, one canned cell result."""

    def __init__(self) -> None:
        self.executed: list[str] = []

    def drain_events(self) -> list[dict[str, Any]]:
        return []

    async def exec_cell(self, code: str) -> CellResult:
        self.executed.append(code)
        return CellResult(ok=True, stdout="", stderr="", result="42")

    def interrupt(self) -> None:
        pass


async def _run_scripted_turn(**loop_kwargs: Any) -> tuple[str, list[dict[str, Any]], int, TurnUsage]:
    kernel = _StubKernel()
    usage = TurnUsage()
    answer, messages, tokens = await agent_loop(
        _ScriptedClient(),  # type: ignore[arg-type]
        "fake-model",
        "sys",
        [{"role": "user", "content": "6 * 7?"}],
        kernel,  # type: ignore[arg-type]
        usage_stats=usage,
        **loop_kwargs,
    )
    return answer, messages, tokens, usage


def test_agent_loop_defaults_to_the_shared_no_op_observer() -> None:
    param = inspect.signature(agent_loop).parameters["observer"]
    assert param.default is NO_OBSERVER
    assert isinstance(param.default, TurnObserver)


async def test_default_observer_is_a_no_op_and_the_turn_is_unchanged() -> None:
    answer_default, messages_default, tokens_default, usage_default = await _run_scripted_turn()
    answer_bare, messages_bare, tokens_bare, usage_bare = await _run_scripted_turn(observer=TurnObserver())

    assert (answer_bare, messages_bare, tokens_bare) == (answer_default, messages_default, tokens_default)
    assert usage_bare.to_dict() == usage_default.to_dict()

    # Pinned so "unchanged" is measured against a transcript, not just itself.
    assert answer_default == "The answer is 42."
    assert tokens_default == 120
    assert messages_default == [
        {"role": "user", "content": "6 * 7?"},
        {
            "role": "assistant",
            "content": "Checking...",
            "tool_calls": [
                {
                    "id": "tc-1",
                    "type": "function",
                    "function": {"name": "ipython", "arguments": '{"code": "6 * 7"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "tc-1", "content": "42"},
        {"role": "assistant", "content": "The answer is 42."},
    ]
    assert usage_default.total_prompt_tokens == 240


def test_base_observer_hooks_are_all_no_ops() -> None:
    observer = TurnObserver()
    compaction = CompactionResult(messages=[], reason=CompactionReason.NOTHING_TO_DO)
    cell = CellResult(ok=True, stdout="", stderr="", result="2")

    assert observer.on_status("Thinking...") is None
    assert observer.on_status(None) is None
    assert observer.on_text_delta("hi") is None
    assert observer.on_thinking_delta("hmm") is None
    assert observer.on_tool_call("tc-1", "1 + 1") is None
    assert observer.on_tool_result("tc-1", cell) is None
    assert observer.on_compaction(compaction) is None
    assert observer.on_bash_notice("[bash-done pid:1 exit:0 duration:0.1s]") is None
    assert observer.on_steering("go left") is None
    assert observer.on_todo([{"text": "step", "status": "pending"}]) is None


class _TextOnlyObserver(TurnObserver):
    """Overrides a single hook; everything else stays the inherited no-op."""

    def __init__(self) -> None:
        self.deltas: list[str] = []

    def on_text_delta(self, text: str) -> None:
        self.deltas.append(text)


async def test_subclass_overriding_only_text_delta_receives_deltas_and_ignores_the_rest() -> None:
    observer = _TextOnlyObserver()
    answer, _, _, _ = await _run_scripted_turn(observer=observer)

    assert observer.deltas == ["Checking...", "The answer is 42."]
    assert answer == "The answer is 42."
    # The other seven events are inherited no-ops: calling them cannot raise.
    for hook in HOOKS:
        if hook == "on_text_delta":
            assert getattr(_TextOnlyObserver, hook) is not getattr(TurnObserver, hook)
        else:
            assert getattr(_TextOnlyObserver, hook) is getattr(TurnObserver, hook)

    assert observer.on_status("Thinking...") is None
    assert observer.on_thinking_delta("hmm") is None
    assert observer.on_tool_call("tc-1", "1 + 1") is None
    assert observer.on_tool_result("tc-1", CellResult(ok=True, stdout="", stderr="", result="2")) is None
    assert observer.on_compaction(CompactionResult(messages=[])) is None
    assert observer.on_bash_notice("[bash-done pid:1 exit:0]") is None
    assert observer.on_steering("go left") is None
    assert observer.on_todo([{"text": "step", "status": "pending"}]) is None


async def test_events_arrive_in_the_order_the_old_callbacks_did() -> None:
    observer = RecordingObserver()
    await _run_scripted_turn(observer=observer)

    rendered = [name for name, _ in observer.log if name in {"text", "tool_call", "tool_result"}]
    assert rendered == ["text", "tool_call", "tool_result", "text"]

    # The same ordering relative to status transitions the loop used to signal.
    assert observer.log == [
        ("status", "Thinking..."),
        ("status", None),
        ("text", "Checking..."),
        ("status", None),
        ("tool_call", ("tc-1", "6 * 7")),
        ("status", "Running ipython..."),
        ("status", None),
        ("tool_result", ("tc-1", observer.tool_results[0][1])),
        ("status", "Thinking..."),
        ("status", None),
        ("text", "The answer is 42."),
        ("status", None),
    ]
    assert observer.text_deltas == ["Checking...", "The answer is 42."]
    assert [tc_id for tc_id, _ in observer.tool_calls] == ["tc-1"]
    assert observer.tool_results[0][1].result == "42"


def _loop_ast(module: Any = loop_mod) -> ast.Module:
    path = module.__file__
    assert path is not None
    return ast.parse(Path(path).read_text(encoding="utf-8"))


def _function(tree: ast.Module, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"{name} not found in core/loop.py")


def _params(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.arg]:
    return [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]


def test_agent_loop_takes_an_observer_and_no_callback_parameters() -> None:
    # The budgets are a tripwire on turn configuration accumulating, not a target.
    # They count plain knob parameters too (`progress_every` was the last raise),
    # which is the point: adding one is a decision to make deliberately.
    # Raised 16 -> 18 deliberately for todo_sink + initial_todos: the todo
    # list is core turn state (persisted on Session), like progress_every,
    # not a new knob per transport. Receiving it was the alternative; the
    # loop owns validation/compaction re-injection, so the sink belongs here.
    for module, name, limit in (
        (loop_mod, "agent_loop", 18),
        (loop_model, "_call_model", 9),
    ):
        params = _params(_function(_loop_ast(module), name))
        assert len(params) <= limit, [p.arg for p in params]
        for param in params:
            annotation = ast.unparse(param.annotation) if param.annotation is not None else ""
            assert "Callable" not in annotation, f"{name}({param.arg}: {annotation})"

    agent_loop_params = [p.arg for p in _params(_function(_loop_ast(), "agent_loop"))]
    assert "observer" in agent_loop_params
    assert not [name for name in agent_loop_params if name.startswith("on_")]


def test_loop_module_keeps_no_on_star_identifiers() -> None:
    tree = _loop_ast()
    path = loop_mod.__file__
    assert path is not None
    source = Path(path).read_text(encoding="utf-8")

    # No `if on_x:` / `on_x=` leftovers, allowing `observer.on_x(...)` port calls.
    assert re.search(r"(?<![.\w])on_[a-z]", source) is None

    identifiers: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            identifiers.add(node.id)
        elif isinstance(node, ast.arg) or (isinstance(node, ast.keyword) and node.arg is not None):
            identifiers.add(node.arg)
        # ast.Attribute is skipped on purpose: `observer.on_text_delta` is the port.
    assert not sorted(name for name in identifiers if name.startswith("on_"))
