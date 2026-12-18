"""Todo tool: validation, loop execution, progress settlement, persistence."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeStream, RecordingObserver

from quartz.core.events import TurnObserver
from quartz.core.loop import agent_loop
from quartz.core.progress import ProgressCheckpointer
from quartz.core.session import Session
from quartz.core.todo import (
    count_completed,
    format_todo_progress_line,
    is_todo_complete,
    merge_todos,
    normalize_todos,
    parse_todo_arguments,
    render_todo_lines,
    todo_items_from_messages,
)
from quartz.kernel.base import CellResult
from quartz.providers.base import TextDelta, ToolCallDelta, Usage, UsageEvent


class _StubKernel:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self._todo_handler: Any = None

    def set_todo_handler(self, handler: Any) -> None:
        self._todo_handler = handler

    def drain_events(self) -> list[dict[str, Any]]:
        return []

    async def exec_cell(self, code: str, timeout: float | None = None) -> CellResult:
        del timeout
        self.executed.append(code)
        if code.startswith("TODO:"):
            payload = json.loads(code.removeprefix("TODO:"))
            assert self._todo_handler is not None
            try:
                res = await self._todo_handler(payload)
            except Exception as exc:
                return CellResult(ok=False, stdout="", stderr=f"{type(exc).__name__}: {exc}", result=None)
            return CellResult(ok=True, stdout="", stderr="", result=res.get("message", ""))
        return CellResult(ok=True, stdout="", stderr="", result="2")

    def interrupt(self) -> None:
        pass


class _ScriptedClient:
    """Plays a fixed script of assistant responses (tool calls / text)."""

    def __init__(self, script: list[list[Any]]) -> None:
        self._script = script
        self.calls = 0
        self.seen: list[list[dict[str, Any]]] = []

    async def stream(self, model, messages, tools=None, *, effort=None):
        del model, tools, effort
        self.seen.append([dict(m) for m in messages])
        events = self._script[min(self.calls, len(self._script) - 1)]
        self.calls += 1
        return FakeStream([*events, UsageEvent(usage=Usage(input_tokens=100, output_tokens=20))])


class _RecordingStore:
    """TodoStore double recording every set_todos call."""

    def __init__(self) -> None:
        self.calls: list[list[dict[str, str]]] = []

    def set_todos(self, todos: list[dict[str, str]]) -> None:
        self.calls.append([dict(t) for t in todos])


def _todo_call(call_id: str, todos: Any) -> ToolCallDelta:
    return ToolCallDelta(
        index=0,
        id=call_id,
        name="ipython",
        arguments_delta=json.dumps({"code": "TODO:" + json.dumps(todos)}),
    )


def _cell_call(call_id: str, code: str = "1 + 1") -> ToolCallDelta:
    return ToolCallDelta(
        index=0,
        id=call_id,
        name="ipython",
        arguments_delta=json.dumps({"code": code}),
    )


def test_normalize_todos_defaults_status_and_collapses_whitespace() -> None:
    items = normalize_todos([{"text": "  step   one "}, {"text": "two", "status": "active"}])
    assert items == [
        {"text": "step one", "status": "pending"},
        {"text": "two", "status": "active"},
    ]
    assert normalize_todos(None) == []
    assert normalize_todos([]) == []


def test_normalize_todos_accepts_status_and_text_aliases() -> None:
    items = normalize_todos(
        [
            {"text": "a", "status": "in_progress"},
            {"content": "b", "status": "IN-PROGRESS"},
            {"title": "c", "status": "done"},
            {"text": "d", "status": "complete"},
            {"text": "e", "status": "todo"},
            {"text": "f", "status": "doing"},
        ]
    )
    assert items == [
        {"text": "a", "status": "active"},
        {"text": "b", "status": "active"},
        {"text": "c", "status": "completed"},
        {"text": "d", "status": "completed"},
        {"text": "e", "status": "pending"},
        {"text": "f", "status": "active"},
    ]


def test_normalize_todos_rejects_malformed_payloads() -> None:
    with pytest.raises(ValueError, match="must be a list"):
        normalize_todos("nope")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-empty text"):
        normalize_todos([{"text": "  ", "status": "pending"}])
    with pytest.raises(ValueError, match="unknown status"):
        normalize_todos([{"text": "x", "status": "blocked"}])
    with pytest.raises(ValueError, match="must be an object"):
        normalize_todos(["x"])  # type: ignore[list-item]


def test_normalize_todos_truncates_long_lists_and_text() -> None:
    items = normalize_todos([{"text": "x" * 500, "status": "pending"}] * 30)
    assert len(items) == 20
    assert len(items[0]["text"]) == 120


def test_parse_todo_arguments_accepts_dict_and_json_string() -> None:
    payload = {"todos": [{"text": "a", "status": "completed"}]}
    assert parse_todo_arguments(payload) == [{"text": "a", "status": "completed"}]
    assert parse_todo_arguments(json.dumps(payload)) == [{"text": "a", "status": "completed"}]
    # Extra legacy keys (like plan_confirmed) are ignored cleanly.
    assert parse_todo_arguments({"todos": [{"text": "a", "status": "active"}], "plan_confirmed": True}) == [
        {"text": "a", "status": "active"}
    ]
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_todo_arguments("{not json")


def test_merge_todos_completed_is_sticky_when_omitted() -> None:
    existing = normalize_todos(
        [
            {"text": "reproduce", "status": "pending"},
            {"text": "fix", "status": "pending"},
            {"text": "verify", "status": "pending"},
        ]
    )
    step1 = merge_todos(
        existing,
        normalize_todos(
            [
                {"text": "reproduce", "status": "completed"},
                {"text": "fix", "status": "active"},
                {"text": "verify", "status": "pending"},
            ]
        ),
    )
    assert format_todo_progress_line(step1) == "1/3 steps"
    # The model stops resending finished work — completed steps stick.
    step2 = merge_todos(
        step1,
        normalize_todos(
            [
                {"text": "fix", "status": "active"},
                {"text": "verify", "status": "pending"},
            ]
        ),
    )
    assert step2 == [
        {"text": "reproduce", "status": "completed"},
        {"text": "fix", "status": "active"},
        {"text": "verify", "status": "pending"},
    ]


def test_merge_todos_completed_cannot_regress() -> None:
    existing = [{"text": "a", "status": "completed"}]
    assert merge_todos(existing, [{"text": "a", "status": "active"}]) == [{"text": "a", "status": "completed"}]
    assert merge_todos(existing, [{"text": "a", "status": "pending"}]) == [{"text": "a", "status": "completed"}]


def test_merge_todos_empty_payload_is_explicit_clear() -> None:
    assert merge_todos([{"text": "a", "status": "completed"}], []) == []


def test_merge_todos_sheds_uncompleted_and_adds_new() -> None:
    existing = normalize_todos(
        [
            {"text": "keep", "status": "active"},
            {"text": "drop me", "status": "pending"},
        ]
    )
    merged = merge_todos(
        existing,
        normalize_todos(
            [
                {"text": "keep", "status": "completed"},
                {"text": "brand new", "status": "pending"},
            ]
        ),
    )
    assert merged == [
        {"text": "keep", "status": "completed"},
        {"text": "brand new", "status": "pending"},
    ]


def test_merge_todos_duplicate_text_matches_by_occurrence() -> None:
    existing = normalize_todos(
        [
            {"text": "step", "status": "completed"},
            {"text": "step", "status": "pending"},
        ]
    )
    merged = merge_todos(existing, normalize_todos([{"text": "step", "status": "active"}]))
    # First occurrence matched (sticky completed); second is an uncompleted
    # item the payload no longer sends, so it drops out.
    assert merged == [{"text": "step", "status": "completed"}]


async def test_agent_loop_completed_steps_survive_omission() -> None:
    store = _RecordingStore()
    client = _ScriptedClient(
        [
            [
                _todo_call(
                    "tc-0",
                    [
                        {"text": "one", "status": "active"},
                        {"text": "two", "status": "pending"},
                        {"text": "three", "status": "pending"},
                    ],
                )
            ],
            [
                _todo_call(
                    "tc-1",
                    [
                        {"text": "one", "status": "completed"},
                        {"text": "two", "status": "active"},
                        {"text": "three", "status": "pending"},
                    ],
                )
            ],
            [_todo_call("tc-2", [{"text": "two", "status": "active"}, {"text": "three", "status": "pending"}])],
            [TextDelta(text="Done.")],
        ]
    )
    _, updated, _ = await agent_loop(
        client,
        "fake-model",
        "sys",  # type: ignore[arg-type]
        [{"role": "user", "content": "go"}],
        _StubKernel(),  # type: ignore[arg-type]
        todo_sink=store,
    )
    final = store.calls[-1]
    assert final == [
        {"text": "one", "status": "completed"},
        {"text": "two", "status": "active"},
        {"text": "three", "status": "pending"},
    ]
    results = [m["content"] for m in updated if m.get("role") == "tool"]
    assert "1/3 steps" in results[-1]


def test_counts_and_line_rendering() -> None:
    items = normalize_todos(
        [
            {"text": "one", "status": "completed"},
            {"text": "two", "status": "active"},
            {"text": "three", "status": "pending"},
        ]
    )
    assert count_completed(items) == 1
    assert format_todo_progress_line(items) == "1/3 steps"
    lines = render_todo_lines(items)
    assert lines == ["[x] one", "[>] two", "[ ] three"]
    assert render_todo_lines([]) == []


def test_todo_items_from_messages_folds_and_skips_garbage() -> None:
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {"function": {"name": "update_todo", "arguments": '{"todos": [{"text": "old", "status": "pending"}]}'}}
            ],
        },
        {"role": "assistant", "tool_calls": [{"function": {"name": "ipython", "arguments": "{}"}}]},
        {
            "role": "assistant",
            "tool_calls": [{"function": {"name": "update_todo", "arguments": "not-json"}}],
        },
        {
            "role": "assistant",
            "tool_calls": [
                {"function": {"name": "update_todo", "arguments": '{"todos": [{"text": "new", "status": "active"}]}'}}
            ],
        },
    ]
    # Folded through merge_todos: "old" was never completed and the final
    # payload omits it, so only the newest step remains.
    assert todo_items_from_messages(messages) == [{"text": "new", "status": "active"}]
    assert todo_items_from_messages([]) == []


async def test_agent_loop_executes_update_todo_and_persists_via_sink() -> None:
    store = _RecordingStore()
    client = _ScriptedClient(
        [
            [
                _todo_call(
                    "tc-todo", [{"text": "step one", "status": "active"}, {"text": "step two", "status": "pending"}]
                )
            ],
            [_cell_call("tc-cell")],
            [TextDelta(text="All done.")],
        ]
    )
    observer = RecordingObserver()
    messages: list[dict[str, Any]] = [{"role": "user", "content": "do the thing"}]
    answer, updated, _ = await agent_loop(
        client,  # type: ignore[arg-type]
        "fake-model",
        "sys",
        messages,
        _StubKernel(),  # type: ignore[arg-type]
        observer=observer,
        todo_sink=store,
    )

    assert answer == "All done."
    assert store.calls == [[{"text": "step one", "status": "active"}, {"text": "step two", "status": "pending"}]]
    assert observer.todos == store.calls
    tool_results = [m["content"] for m in updated if m.get("role") == "tool"]
    assert "Todo list updated: 0/2 steps completed." in tool_results[0]
    # The cell still ran afterwards.
    assert any(m.get("role") == "tool" and m.get("content") == "2" for m in updated)


async def test_agent_loop_invalid_todo_is_a_tool_error_not_a_crash() -> None:
    client = _ScriptedClient(
        [
            [_todo_call("tc-bad", [{"text": "", "status": "bogus"}])],
            [TextDelta(text="Recovered.")],
        ]
    )
    store = _RecordingStore()
    _, updated, _ = await agent_loop(
        client,  # type: ignore[arg-type]
        "fake-model",
        "sys",
        [{"role": "user", "content": "go"}],
        _StubKernel(),  # type: ignore[arg-type]
        todo_sink=store,
    )
    errors = [m["content"] for m in updated if m.get("role") == "tool"]
    assert errors and "ValueError" in errors[0] and "non-empty text" in errors[0]
    assert store.calls == []


async def test_todo_helper_over_real_kernel_rpc(tmp_path: Path) -> None:
    from quartz.kernel.client import KernelClient

    store = _RecordingStore()
    observer = RecordingObserver()
    kernel = KernelClient(cwd=tmp_path, prewarm=False)
    await kernel.astart()
    try:
        client = _ScriptedClient(
            [
                [
                    _cell_call(
                        "tc-1",
                        'update_todo([{"text": "step 1", "status": "active"}, {"text": "step 2", "status": "pending"}])',
                    )
                ],
                [
                    _cell_call(
                        "tc-2",
                        'update_todo([{"text": "step 1", "status": "completed"}, {"text": "step 2", "status": "active"}])',
                    )
                ],
                [_cell_call("tc-3", "update_todo([])")],
                [TextDelta(text="Done.")],
            ]
        )
        answer, updated, _ = await agent_loop(
            client,  # type: ignore[arg-type]
            "fake-model",
            "sys",
            [{"role": "user", "content": "go"}],
            kernel,
            observer=observer,
            todo_sink=store,
        )
        assert answer == "Done."
        assert store.calls == [
            [{"text": "step 1", "status": "active"}, {"text": "step 2", "status": "pending"}],
            [{"text": "step 1", "status": "completed"}, {"text": "step 2", "status": "active"}],
            [],
        ]
        assert observer.todos == store.calls
        tool_results = [m["content"] for m in updated if m.get("role") == "tool"]
        assert "0/2 steps" in tool_results[0]
        assert "1/2 steps" in tool_results[1]
        assert "Todo list cleared." in tool_results[2]
    finally:
        await kernel.aclose()


async def test_todo_activity_delays_the_next_checkpoint() -> None:
    # Cells, then a todo update, then more cells: only the post-todo stretch counts.
    client = _ScriptedClient(
        [
            [_cell_call("tc-0")],
            [_todo_call("tc-1", [{"text": "step", "status": "completed"}])],
            [_cell_call("tc-2")],
            [_cell_call("tc-3")],
            [TextDelta(text="Done.")],
        ]
    )
    _, updated, _ = await agent_loop(
        client,  # type: ignore[arg-type]
        "fake-model",
        "sys",
        [{"role": "user", "content": "go"}],
        _StubKernel(),  # type: ignore[arg-type]
        progress_every=2,
    )
    notices = [m for m in updated if m.get("role") == "user" and str(m.get("content", "")).startswith("[progress]")]
    # 1 cell, reset by todo, then 2 cells -> exactly one checkpoint after tc-3.
    assert len(notices) == 1


def test_checkpointer_todo_activity_resets_and_settles() -> None:
    checkpointer = ProgressCheckpointer(2)
    checkpointer.record(2)
    assert checkpointer.take(user_was_told=False) is not None
    checkpointer.note_todo_update()
    assert checkpointer.since == 0
    # Settled: refuse() now gives up immediately instead of refusing.
    assert checkpointer.refuse() is None


def test_session_todos_round_trip_through_jsonl(tmp_path: Path) -> None:
    session = Session.create(tmp_path)
    session._ensure_meta_written()
    session.set_todos(normalize_todos([{"text": "one", "status": "completed"}, {"text": "two", "status": "active"}]))

    loaded, _ = Session.load(session.id, sessions_dir=session.sessions_dir)
    assert loaded.todos == [
        {"text": "one", "status": "completed"},
        {"text": "two", "status": "active"},
    ]

    # Clearing persists as meta_patch None -> empty on reload.
    session.set_todos([])
    reloaded, _ = Session.load(session.id, sessions_dir=session.sessions_dir)
    assert reloaded.todos == []


def test_session_set_todos_writes_single_atomic_meta_patch(tmp_path: Path) -> None:
    session = Session.create(tmp_path)
    session._ensure_meta_written()
    before_lines = session.jsonl_path.read_text(encoding="utf-8").splitlines()
    session.set_todos(normalize_todos([{"text": "ship", "status": "active"}]))
    after_lines = session.jsonl_path.read_text(encoding="utf-8").splitlines()
    assert len(after_lines) == len(before_lines) + 1
    patch_rec = json.loads(after_lines[-1])
    assert patch_rec["type"] == "meta_patch"
    assert patch_rec["patch"]["todos"] == [{"text": "ship", "status": "active"}]


def test_session_todos_recover_from_transcript_when_meta_absent(tmp_path: Path) -> None:
    session = Session.create(tmp_path)
    session._ensure_meta_written()
    session.save_messages(
        [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tc-todo",
                        "type": "function",
                        "function": {
                            "name": "update_todo",
                            "arguments": '{"todos": [{"text": "from log", "status": "pending"}]}',
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "tc-todo", "content": "Todo list updated: 0/1 steps completed."},
        ]
    )
    loaded, _ = Session.load(session.id, sessions_dir=session.sessions_dir)
    assert loaded.todos == [{"text": "from log", "status": "pending"}]


def test_base_observer_on_todo_is_a_no_op() -> None:
    assert TurnObserver().on_todo([{"text": "x", "status": "pending"}]) is None


def test_is_todo_complete() -> None:
    assert is_todo_complete([]) is False
    assert is_todo_complete([{"text": "a", "status": "completed"}, {"text": "b", "status": "pending"}]) is False
    done = [{"text": "a", "status": "completed"}, {"text": "b", "status": "completed"}]
    assert is_todo_complete(done) is True


def test_merge_todos_starts_fresh_after_all_completed() -> None:
    finished = [
        {"text": "old 1", "status": "completed"},
        {"text": "old 2", "status": "completed"},
    ]
    # Brand-new task omits finished steps -> replaces cleanly without retaining old items.
    assert merge_todos(finished, [{"text": "new 1", "status": "active"}, {"text": "new 2", "status": "pending"}]) == [
        {"text": "new 1", "status": "active"},
        {"text": "new 2", "status": "pending"},
    ]
    # Revising the finished plan by resending old steps + a new step keeps old ones completed.
    assert merge_todos(
        finished,
        [
            {"text": "old 1", "status": "completed"},
            {"text": "old 2", "status": "completed"},
            {"text": "extra 3", "status": "active"},
        ],
    ) == [
        {"text": "old 1", "status": "completed"},
        {"text": "old 2", "status": "completed"},
        {"text": "extra 3", "status": "active"},
    ]


async def test_run_turn_skips_completed_initial_todos_and_rolls_back_on_error(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from quartz.core.loop import TurnUsage
    from quartz.core.turn import TurnStatus, TurnView, run_interactive_turn, run_turn

    session = Session.create(tmp_path)
    session.set_todos([{"text": "done 1", "status": "completed"}, {"text": "done 2", "status": "completed"}])

    captured_initial: list[Any] = []

    async def _ok_loop(*args: Any, initial_todos: Any = None, **kwargs: Any) -> tuple[str, list[dict[str, Any]], int]:
        del args, kwargs
        captured_initial.append(initial_todos)
        return "ok", [{"role": "user", "content": "follow up"}], 1

    rt = SimpleNamespace(
        client=object(),
        model="fake-model",
        system_prompt="sys",
        messages=[{"role": "user", "content": "follow up"}],
        kernel=_StubKernel(),
        max_context_tokens=100_000,
        compact_reserve_tokens=8_000,
        keep_recent_tokens=20_000,
        usage_stats=TurnUsage(),
        effort=None,
        progress_every=0,
        active_session=session,
        cell_history=[],
        total_elapsed_s=0.0,
        turn_count=0,
        persist=lambda: None,
    )
    await run_turn(rt, TurnView(), loop_fn=_ok_loop)  # type: ignore[arg-type]
    # All-completed session todos seed [] (not None, which would fall back to transcript).
    assert captured_initial == [[]]

    # Incomplete todos ARE carried over, and rolled back if the turn errors.
    incomplete = [{"text": "step 1", "status": "completed"}, {"text": "step 2", "status": "active"}]
    session.set_todos(incomplete)

    async def _failing_loop(*args: Any, todo_sink: Any = None, initial_todos: Any = None, **kwargs: Any) -> Any:
        del args, kwargs
        captured_initial.append(initial_todos)
        if todo_sink is not None:
            todo_sink.set_todos([{"text": "phantom", "status": "active"}])
        raise RuntimeError("boom")

    outcome = await run_interactive_turn(rt, TurnView(), loop_fn=_failing_loop)  # type: ignore[arg-type]
    assert outcome.status is TurnStatus.ERROR
    assert captured_initial[-1] == incomplete
    assert session.todos == incomplete


def test_cmd_todo_show_and_clear(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from quartz.core.commands import COMMAND_REGISTRY

    session = Session.create(tmp_path)
    rt = SimpleNamespace(active_session=session)
    cmd = COMMAND_REGISTRY.get("/todo")
    assert cmd is not None and cmd.handler is not None

    # Empty -> no active list.
    res = cmd.handler(rt, "")  # type: ignore[arg-type]
    assert res is not None and "No active todo list" in res.body

    # All completed -> also treated as no active list.
    session.set_todos([{"text": "done", "status": "completed"}])
    res = cmd.handler(rt, "")  # type: ignore[arg-type]
    assert res is not None and "No active todo list" in res.body

    # Incomplete -> renders header + lines.
    session.set_todos([{"text": "one", "status": "completed"}, {"text": "two", "status": "active"}])
    res = cmd.handler(rt, "")  # type: ignore[arg-type]
    assert res is not None and "1/2 steps" in res.body and "[x] one" in res.body and "[>] two" in res.body

    # /todo clear -> clears session.todos.
    res = cmd.handler(rt, "clear")  # type: ignore[arg-type]
    assert res is not None and "cleared" in res.body.lower()
    assert session.todos == []

    # Bad arg -> usage error.
    res = cmd.handler(rt, "bogus")  # type: ignore[arg-type]
    assert res is not None and res.kind == "error"
