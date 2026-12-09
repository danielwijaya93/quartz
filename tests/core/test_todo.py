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
    TODO_TOOL_NAME,
    count_completed,
    format_todo_context,
    format_todo_progress_line,
    merge_todos,
    normalize_todos,
    parse_todo_arguments,
    todo_items_from_messages,
)
from quartz.kernel.base import CellResult
from quartz.providers.base import TextDelta, ToolCallDelta, Usage, UsageEvent


class _StubKernel:
    def __init__(self) -> None:
        self.executed: list[str] = []

    def drain_events(self) -> list[dict[str, Any]]:
        return []

    async def exec_cell(self, code: str) -> CellResult:
        self.executed.append(code)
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
        self.confirmed: list[bool] = []

    def set_todos(self, todos: list[dict[str, str]], *, plan_confirmed: bool = False) -> None:
        self.calls.append([dict(t) for t in todos])
        self.confirmed.append(plan_confirmed)


def _todo_call(call_id: str, todos: Any, *, plan_confirmed: bool = False) -> ToolCallDelta:
    return ToolCallDelta(
        index=0,
        id=call_id,
        name=TODO_TOOL_NAME,
        arguments_delta=json.dumps({"todos": todos, "plan_confirmed": plan_confirmed}),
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
    assert parse_todo_arguments(payload) == ([{"text": "a", "status": "completed"}], False)
    assert parse_todo_arguments(json.dumps(payload)) == ([{"text": "a", "status": "completed"}], False)
    confirmed = {"todos": [{"text": "a", "status": "active"}], "plan_confirmed": True}
    assert parse_todo_arguments(confirmed) == ([{"text": "a", "status": "active"}], True)
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_todo_arguments("{not json")
    with pytest.raises(ValueError, match="must be a boolean"):
        parse_todo_arguments({"todos": [], "plan_confirmed": "yes"})


def test_merge_todos_completed_is_sticky_when_omitted() -> None:
    existing = normalize_todos(
        [
            {"text": "reproduce", "status": "pending"},
            {"text": "fix", "status": "pending"},
            {"text": "verify", "status": "pending"},
        ]
    )
    step1 = merge_todos(existing, normalize_todos([
        {"text": "reproduce", "status": "completed"},
        {"text": "fix", "status": "active"},
        {"text": "verify", "status": "pending"},
    ]), plan_confirmed=True)
    assert format_todo_progress_line(step1) == "1/3 steps"
    # Confirmed plan: the model stops resending finished work — the bug.
    step2 = merge_todos(step1, normalize_todos([
        {"text": "fix", "status": "active"},
        {"text": "verify", "status": "pending"},
    ]), plan_confirmed=True)
    assert step2 == [
        {"text": "reproduce", "status": "completed"},
        {"text": "fix", "status": "active"},
        {"text": "verify", "status": "pending"},
    ]


def test_merge_todos_completed_cannot_regress() -> None:
    existing = [{"text": "a", "status": "completed"}]
    assert merge_todos(existing, [{"text": "a", "status": "active"}], plan_confirmed=True) == [
        {"text": "a", "status": "completed"}
    ]
    assert merge_todos(existing, [{"text": "a", "status": "pending"}], plan_confirmed=True) == [
        {"text": "a", "status": "completed"}
    ]


def test_merge_todos_unconfirmed_is_plain_replace() -> None:
    # Exploration working set: payload is the whole truth, completed items
    # the model stops sending simply drop out (no pin, no counter shown).
    existing = normalize_todos([
        {"text": "scratch one", "status": "completed"},
        {"text": "scratch two", "status": "active"},
    ])
    merged = merge_todos(existing, normalize_todos([{"text": "scratch two", "status": "active"}]))
    assert merged == [{"text": "scratch two", "status": "active"}]


def test_merge_todos_empty_payload_is_explicit_clear() -> None:
    assert merge_todos([{"text": "a", "status": "completed"}], []) == []


def test_merge_todos_sheds_uncompleted_and_adds_new() -> None:
    existing = normalize_todos([
        {"text": "keep", "status": "active"},
        {"text": "drop me", "status": "pending"},
    ])
    merged = merge_todos(existing, normalize_todos([
        {"text": "keep", "status": "completed"},
        {"text": "brand new", "status": "pending"},
    ]))
    assert merged == [
        {"text": "keep", "status": "completed"},
        {"text": "brand new", "status": "pending"},
    ]


def test_merge_todos_duplicate_text_matches_by_occurrence() -> None:
    existing = normalize_todos([
        {"text": "step", "status": "completed"},
        {"text": "step", "status": "pending"},
    ])
    merged = merge_todos(existing, normalize_todos([{"text": "step", "status": "active"}]), plan_confirmed=True)
    # First occurrence matched (sticky completed); second is an uncompleted
    # item the payload no longer sends, so it drops out.
    assert merged == [{"text": "step", "status": "completed"}]


async def test_agent_loop_completed_steps_survive_omission() -> None:
    store = _RecordingStore()
    client = _ScriptedClient([
        [_todo_call("tc-0", [{"text": "one", "status": "active"}, {"text": "two", "status": "pending"}, {"text": "three", "status": "pending"}], plan_confirmed=True)],
        [_todo_call("tc-1", [{"text": "one", "status": "completed"}, {"text": "two", "status": "active"}, {"text": "three", "status": "pending"}])],
        [_todo_call("tc-2", [{"text": "two", "status": "active"}, {"text": "three", "status": "pending"}])],
        [TextDelta(text="Done.")],
    ])
    _, updated, _ = await agent_loop(
        client, "fake-model", "sys",  # type: ignore[arg-type]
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


def test_counts_and_context_rendering() -> None:
    items = normalize_todos(
        [
            {"text": "one", "status": "completed"},
            {"text": "two", "status": "active"},
            {"text": "three", "status": "pending"},
        ]
    )
    assert count_completed(items) == 1
    assert format_todo_progress_line(items) == "1/3 steps"
    context = format_todo_context(items)
    assert context.startswith("[todo] Current task list (unconfirmed working set):")
    assert "[x] one" in context and "[>] two" in context and "[ ] three" in context
    confirmed_context = format_todo_context(items, plan_confirmed=True)
    assert confirmed_context.startswith("[todo] Current task list (confirmed plan):")
    assert format_todo_context([]) == ""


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
            "tool_calls": [
                {"function": {"name": "update_todo", "arguments": "not-json"}}
            ],
        },
        {
            "role": "assistant",
            "tool_calls": [
                {"function": {"name": "update_todo", "arguments": '{"todos": [{"text": "new", "status": "active"}]}'}}
            ],
        },
    ]
    # Folded through apply_todos: "old" was never completed and the final
    # payload omits it, so only the newest step remains; never confirmed.
    assert todo_items_from_messages(messages) == ([{"text": "new", "status": "active"}], False)
    assert todo_items_from_messages([]) == ([], False)


async def test_agent_loop_executes_update_todo_and_persists_via_sink() -> None:
    store = _RecordingStore()
    client = _ScriptedClient(
        [
            [_todo_call("tc-todo", [{"text": "step one", "status": "active"}, {"text": "step two", "status": "pending"}])],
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
    assert errors and errors[0].startswith("Error validating update_todo:")
    assert store.calls == []


async def test_todo_update_settles_an_owed_progress_checkpoint() -> None:
    # progress_every=1: the first silent cell owes an update; answering with a
    # confirmed (user-visible) update_todo settles it instead of being refused.
    client = _ScriptedClient(
        [
            [_cell_call("tc-0")],
            [_todo_call("tc-1", [{"text": "step", "status": "active"}], plan_confirmed=True)],
            [_cell_call("tc-2")],
            [TextDelta(text="Done.")],
        ]
    )
    _, updated, _ = await agent_loop(
        client,  # type: ignore[arg-type]
        "fake-model",
        "sys",
        [{"role": "user", "content": "go"}],
        _StubKernel(),  # type: ignore[arg-type]
        progress_every=1,
    )
    refusals = [m for m in updated if m.get("role") == "tool" and "Update the user first" in str(m.get("content"))]
    assert refusals == []
    notices = [
        m for m in updated
        if m.get("role") == "user" and str(m.get("content", "")).startswith("[progress]")
    ]
    # Checkpoint #1 was settled by the confirmed todo (its calls ran, see refusals above).
    # The following silent cell legitimately raises checkpoint #2 — the todo
    # demotes forced prose, it does not disable the fallback.
    assert len(notices) == 2


async def test_unconfirmed_todo_does_not_settle_progress_checkpoint() -> None:
    # Unconfirmed working sets are hidden from the user, so they must not
    # settle an owed [progress] checkpoint.
    client = _ScriptedClient(
        [
            [_cell_call("tc-0")],
            [_todo_call("tc-1", [{"text": "private note", "status": "active"}], plan_confirmed=False)],
            [TextDelta(text="Still exploring..."), _cell_call("tc-2")],
            [TextDelta(text="Done.")],
        ]
    )
    _, updated, _ = await agent_loop(
        client,  # type: ignore[arg-type]
        "fake-model",
        "sys",
        [{"role": "user", "content": "go"}],
        _StubKernel(),  # type: ignore[arg-type]
        progress_every=1,
    )
    refusals = [m for m in updated if m.get("role") == "tool" and "Update the user first" in str(m.get("content"))]
    assert len(refusals) == 1
    assert refusals[0]["tool_call_id"] == "tc-1"


async def test_todo_activity_delays_the_next_checkpoint() -> None:
    # Cells, then a confirmed todo update, then more cells: only the post-todo stretch counts.
    client = _ScriptedClient(
        [
            [_cell_call("tc-0")],
            [_todo_call("tc-1", [{"text": "step", "status": "completed"}], plan_confirmed=True)],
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
    notices = [
        m for m in updated
        if m.get("role") == "user" and str(m.get("content", "")).startswith("[progress]")
    ]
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


def test_session_plan_confirmed_round_trips_and_clears(tmp_path: Path) -> None:
    session = Session.create(tmp_path)
    session._ensure_meta_written()
    session.set_todos(
        normalize_todos([{"text": "one", "status": "active"}]), plan_confirmed=True
    )
    assert session.plan_confirmed is True

    loaded, _ = Session.load(session.id, sessions_dir=session.sessions_dir)
    assert loaded.plan_confirmed is True
    assert loaded.todos == [{"text": "one", "status": "active"}]

    # Explicit clear unconfirms.
    session.set_todos([])
    assert session.plan_confirmed is False
    reloaded, _ = Session.load(session.id, sessions_dir=session.sessions_dir)
    assert reloaded.plan_confirmed is False


def test_apply_todos_confirmation_latches_until_clear() -> None:
    from quartz.core.todo import apply_todos

    items, confirmed = apply_todos([], False, [{"text": "a", "status": "pending"}], False)
    assert (items, confirmed) == ([{"text": "a", "status": "pending"}], False)
    items, confirmed = apply_todos(
        items, confirmed, [{"text": "a", "status": "active"}], True
    )
    assert confirmed is True
    # Later unconfirmed payloads stay confirmed (and sticky).
    items, confirmed = apply_todos(items, confirmed, [{"text": "a", "status": "completed"}], False)
    assert (items, confirmed) == ([{"text": "a", "status": "completed"}], True)
    items, confirmed = apply_todos(items, confirmed, [], False)
    assert (items, confirmed) == ([], False)


def test_apply_todos_first_confirmation_replaces_exploration_verbatim() -> None:
    from quartz.core.todo import apply_todos

    exploration = [
        {"text": "read old files", "status": "completed"},
        {"text": "check logs", "status": "active"},
    ]
    agreed = [
        {"text": "implement fix", "status": "active"},
        {"text": "run tests", "status": "pending"},
    ]
    items, confirmed = apply_todos(exploration, False, agreed, True)
    assert confirmed is True
    assert items == agreed


def test_session_set_todos_writes_single_atomic_meta_patch(tmp_path: Path) -> None:
    session = Session.create(tmp_path)
    session._ensure_meta_written()
    before_lines = session.jsonl_path.read_text(encoding="utf-8").splitlines()
    session.set_todos(normalize_todos([{"text": "ship", "status": "active"}]), plan_confirmed=True)
    after_lines = session.jsonl_path.read_text(encoding="utf-8").splitlines()
    assert len(after_lines) == len(before_lines) + 1
    patch_rec = json.loads(after_lines[-1])
    assert patch_rec["type"] == "meta_patch"
    assert patch_rec["patch"]["plan_confirmed"] is True
    assert patch_rec["patch"]["todos"] == [{"text": "ship", "status": "active"}]


async def test_agent_loop_unconfirmed_working_set_is_replaceable() -> None:
    store = _RecordingStore()
    client = _ScriptedClient([
        [_todo_call("tc-0", [{"text": "explore a", "status": "active"}, {"text": "explore b", "status": "pending"}])],
        [_todo_call("tc-1", [{"text": "explore b", "status": "active"}])],
        [TextDelta(text="Done.")],
    ])
    _, _, _ = await agent_loop(
        client, "fake-model", "sys",  # type: ignore[arg-type]
        [{"role": "user", "content": "go"}],
        _StubKernel(),  # type: ignore[arg-type]
        todo_sink=store,
    )
    assert store.calls[-1] == [{"text": "explore b", "status": "active"}]
    assert store.confirmed == [False, False]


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
