"""Tests for out-of-band IPython cell tracing (`quartz.core.trace`) and `/trace`."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from quartz.core.commands import COMMAND_REGISTRY, CommandResult
from quartz.core.loop import TurnUsage, agent_loop
from quartz.core.runtime import AgentRuntime
from quartz.core.session import Session
from quartz.core.trace import (
    CellTraceEntry,
    default_trace_path,
    extract_error_type,
    extract_helper_calls,
    read_cell_traces,
    record_cell_trace,
    truncate_preview,
)
from quartz.kernel.base import CellResult
from quartz.kernel.fake import FakeKernel
from quartz.providers.base import CompletionResult, ToolCall, Usage


def _entry(
    *,
    ts: float = 1_700_000_000.0,
    session_id: str | None = "sess-a",
    run_id: str | None = None,
    cell_id: str = "tc-1",
    duration_ms: float = 42.0,
    ok: bool = True,
    error_type: str | None = None,
    helpers: tuple[str, ...] = ("read",),
    stdout_preview: str = "hello",
    stderr_preview: str = "",
) -> CellTraceEntry:
    return CellTraceEntry(
        ts=ts,
        session_id=session_id,
        run_id=run_id,
        cell_id=cell_id,
        duration_ms=duration_ms,
        ok=ok,
        error_type=error_type,
        helpers=helpers,
        stdout_preview=stdout_preview,
        stderr_preview=stderr_preview,
    )


def _make_rt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, session_id: str | None = None) -> AgentRuntime:
    monkeypatch.setenv("SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    sess = Session.create(tmp_path)
    if session_id is not None:
        sess.id = session_id
    return AgentRuntime(
        cwd=tmp_path,
        kernel=FakeKernel(tmp_path),
        client=SimpleNamespace(),  # type: ignore[arg-type]
        provider_name="test",
        model="test-model",
        effort="medium",
        system_prompt="sys",
        active_session=sess,
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=100_000,
        compact_reserve_tokens=8_000,
        keep_recent_tokens=16_000,
    )


# --- extract_helper_calls ---


def test_extract_helper_calls_normal_and_mcp_variants() -> None:
    code = """
content = read("src/app.py")
matches = grep("TODO", "src")
files = glob("*.py")
edit("src/app.py", [("a", "b")])
write("out.txt", "ok")
ls(".")
find("*.md")
await bash("pytest -q")
mcp_search("quartz")
mcp.github.list_issues(state="open")
mcp["cua-driver"].click(x=10, y=20)
print(len(content))
"""
    got = extract_helper_calls(code)
    assert got == (
        "bash",
        "edit",
        "find",
        "glob",
        "grep",
        "ls",
        "mcp.cua-driver.click",
        "mcp.github.list_issues",
        "mcp_search",
        "read",
        "write",
    )


def test_extract_helper_calls_deduplicates_and_ignores_non_helpers() -> None:
    code = "read('a')\nread('b')\nprint(sum([1, 2, 3]))\nfoo_bar()\n"
    assert extract_helper_calls(code) == ("read",)


def test_extract_helper_calls_syntax_error_and_empty_fallback() -> None:
    assert extract_helper_calls("") == ()
    assert extract_helper_calls("   \n\t ") == ()
    assert extract_helper_calls("def broken(:\n  read('a')") == ()
    assert extract_helper_calls("read('a')\x00") == ()


def test_truncate_preview_and_error_type() -> None:
    assert truncate_preview("line1\n  line2\tline3", max_chars=200) == "line1 line2 line3"
    long_text = "x" * 300
    preview = truncate_preview(long_text, max_chars=200)
    assert len(preview) == 200
    assert preview.endswith("...")

    tb = "Traceback (most recent call last):\n  File '<cell>', line 1\nValueError: bad input\n"
    assert extract_error_type(tb) == "ValueError"
    assert extract_error_type("TimeoutError") == "TimeoutError"
    assert extract_error_type("") is None


# --- record_cell_trace & read_cell_traces ---


def test_record_and_read_filters_and_ordering(tmp_path: Path) -> None:
    trace_file = tmp_path / "traces" / "cells.jsonl"
    entries = [
        _entry(ts=100.0, session_id="s1", cell_id="c1", duration_ms=50.0, ok=True, helpers=("read",)),
        _entry(
            ts=200.0,
            session_id="s1",
            cell_id="c2",
            duration_ms=1500.0,
            ok=False,
            error_type="RuntimeError",
            helpers=("bash",),
            stderr_preview="RuntimeError: boom",
        ),
        _entry(ts=300.0, session_id="s2", cell_id="c3", duration_ms=1200.0, ok=True, helpers=("rg",)),
        _entry(
            ts=400.0,
            session_id="s2",
            cell_id="c4",
            duration_ms=20.0,
            ok=False,
            error_type="ValueError",
            helpers=("edit",),
            stderr_preview="ValueError: nope",
        ),
    ]
    for e in entries:
        assert record_cell_trace(e, trace_path=trace_file) is True

    # Newest-first ordering
    all_entries = read_cell_traces(trace_path=trace_file, limit=10)
    assert [e.cell_id for e in all_entries] == ["c4", "c3", "c2", "c1"]

    # Limit
    limited = read_cell_traces(trace_path=trace_file, limit=2)
    assert [e.cell_id for e in limited] == ["c4", "c3"]

    # Session filter
    s1 = read_cell_traces(trace_path=trace_file, session_id="s1")
    assert [e.cell_id for e in s1] == ["c2", "c1"]

    # Errors only
    errs = read_cell_traces(trace_path=trace_file, errors_only=True)
    assert [e.cell_id for e in errs] == ["c4", "c2"]

    # Slow filter
    slow = read_cell_traces(trace_path=trace_file, slow_ms=1000.0)
    assert [e.cell_id for e in slow] == ["c3", "c2"]

    # Combined filters
    s1_slow_err = read_cell_traces(trace_path=trace_file, session_id="s1", errors_only=True, slow_ms=1000.0)
    assert [e.cell_id for e in s1_slow_err] == ["c2"]


def test_record_cell_trace_rotation(tmp_path: Path) -> None:
    trace_file = tmp_path / "cells.jsonl"
    first = _entry(ts=1.0, cell_id="c1", stdout_preview="a" * 100)
    second = _entry(ts=2.0, cell_id="c2", stdout_preview="b" * 100)

    assert record_cell_trace(first, trace_path=trace_file, max_bytes=250) is True
    assert record_cell_trace(second, trace_path=trace_file, max_bytes=250) is True

    backup = tmp_path / "cells.jsonl.1"
    assert backup.exists()
    assert trace_file.exists()

    current_entries = read_cell_traces(trace_path=trace_file, limit=10)
    backup_entries = read_cell_traces(trace_path=backup, limit=10)
    assert [e.cell_id for e in current_entries] == ["c2"]
    assert [e.cell_id for e in backup_entries] == ["c1"]


def test_record_cell_trace_best_effort_on_unwritable_path(tmp_path: Path) -> None:
    # A directory path cannot be opened for append as a file.
    bad_path = tmp_path / "not_a_file"
    bad_path.mkdir()
    assert record_cell_trace(_entry(), trace_path=bad_path) is False


def test_read_cell_traces_skips_malformed_lines(tmp_path: Path) -> None:
    trace_file = tmp_path / "cells.jsonl"
    good = _entry(ts=10.0, cell_id="good-1")
    trace_file.write_text(
        "not json at all\n" + json.dumps({"missing": "ts"}) + "\n" + json.dumps(good.to_dict()) + "\n",
        encoding="utf-8",
    )
    entries = read_cell_traces(trace_path=trace_file, limit=10)
    assert [e.cell_id for e in entries] == ["good-1"]


def test_default_trace_path_honors_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = tmp_path / "custom.jsonl"
    monkeypatch.setenv("QUARTZ_TRACE_FILE", str(custom))
    assert default_trace_path() == custom


# --- /trace slash command ---


def test_trace_command_modes_and_empty_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    trace_file = tmp_path / "trace_cmd.jsonl"
    monkeypatch.setenv("QUARTZ_TRACE_FILE", str(trace_file))
    rt = _make_rt(tmp_path, monkeypatch, session_id="sess-11111111")

    cmd = COMMAND_REGISTRY.get("/trace")
    assert cmd is not None and cmd.handler is not None and cmd.immediate is True

    # Empty state
    res_empty = cmd.handler(rt, "")
    assert isinstance(res_empty, CommandResult)
    assert res_empty.kind == "text"
    assert "No matching cell traces" in res_empty.body

    # Seed traces across two sessions
    now = time.time()
    record_cell_trace(
        _entry(
            ts=now - 30,
            session_id="sess-22222222",
            cell_id="other-1",
            duration_ms=250.0,
            ok=True,
            helpers=("ls",),
            stdout_preview="other session output",
        ),
        trace_path=trace_file,
    )
    record_cell_trace(
        _entry(
            ts=now - 20,
            session_id="sess-11111111",
            cell_id="cur-1",
            duration_ms=45.0,
            ok=True,
            helpers=("read", "rg"),
            stdout_preview="found 3 hits",
        ),
        trace_path=trace_file,
    )
    record_cell_trace(
        _entry(
            ts=now - 10,
            session_id="sess-11111111",
            cell_id="cur-2",
            duration_ms=1450.0,
            ok=False,
            error_type="TimeoutError",
            helpers=("bash",),
            stderr_preview="TimeoutError: exceeded 1.4s",
        ),
        trace_path=trace_file,
    )

    # Default: current session only
    res_default = cmd.handler(rt, "")
    assert isinstance(res_default, CommandResult) and res_default.kind == "text"
    assert "found 3 hits" in res_default.body
    assert "TimeoutError: exceeded 1.4s" in res_default.body
    assert "other session output" not in res_default.body
    assert "ok " in res_default.body
    assert "ERR" in res_default.body
    assert "[read,rg]" in res_default.body
    assert "[bash]" in res_default.body

    # /trace <N>
    res_n = cmd.handler(rt, "1")
    assert isinstance(res_n, CommandResult) and res_n.kind == "text"
    assert len([line for line in res_n.body.splitlines() if not line.startswith("Tip: ")]) == 1
    assert "TimeoutError" in res_n.body
    assert "Tip: /trace errors" in res_n.body

    # /trace errors
    res_err = cmd.handler(rt, "errors")
    assert isinstance(res_err, CommandResult) and res_err.kind == "text"
    assert len([line for line in res_err.body.splitlines() if not line.startswith("Tip: ")]) == 1
    assert "ERR" in res_err.body
    assert "found 3 hits" not in res_err.body

    def _entry_lines(body: str) -> list[str]:
        return [line for line in body.splitlines() if not line.startswith("Tip: ")]

    # /trace slow (default >= 1000ms)
    res_slow = cmd.handler(rt, "slow")
    assert isinstance(res_slow, CommandResult) and res_slow.kind == "text"
    assert len(_entry_lines(res_slow.body)) == 1
    assert "1450ms" in res_slow.body

    # /trace slow <ms>
    res_slow_custom = cmd.handler(rt, "slow 40")
    assert isinstance(res_slow_custom, CommandResult) and res_slow_custom.kind == "text"
    assert len(_entry_lines(res_slow_custom.body)) == 2

    # /trace all
    res_all = cmd.handler(rt, "all")
    assert isinstance(res_all, CommandResult) and res_all.kind == "text"
    assert len(_entry_lines(res_all.body)) == 3
    assert "other session output" in res_all.body

    # Fallback to global when current session has no traces
    rt_fresh = _make_rt(tmp_path, monkeypatch, session_id="sess-empty")
    res_fallback = cmd.handler(rt_fresh, "")
    assert isinstance(res_fallback, CommandResult) and res_fallback.kind == "text"
    assert "global" in res_fallback.title
    assert len(_entry_lines(res_fallback.body)) == 3

    # Invalid argument
    res_bad = cmd.handler(rt, "bogus")
    assert isinstance(res_bad, CommandResult) and res_bad.kind == "error"


# --- Integration: agent_loop emits traces without altering tool output ---


class _TwoStepProvider:
    """First call requests two ipython cells (one ok, one error); second returns final answer."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, model: str, messages: list[dict[str, Any]], **kwargs: Any) -> CompletionResult:
        self.calls += 1
        if self.calls == 1:
            return CompletionResult(
                text="",
                tool_calls=[
                    ToolCall(
                        id="call_ok_1",
                        name="ipython",
                        arguments=json.dumps({"code": "read('README.md')\nprint('ok-line')"}),
                    ),
                    ToolCall(
                        id="call_err_2",
                        name="ipython",
                        arguments=json.dumps({"code": "bash('false')\nraise ValueError('bad')"}),
                    ),
                ],
                usage=Usage(input_tokens=10, output_tokens=5),
            )
        return CompletionResult(
            text="Done.",
            tool_calls=[],
            usage=Usage(input_tokens=20, output_tokens=3),
        )


class _ScriptedKernel(FakeKernel):
    def __init__(self, cwd: Path, responses: list[CellResult]) -> None:
        super().__init__(cwd)
        self._responses = list(responses)

    async def exec_cell(self, code: str, timeout: float | None = 120.0) -> CellResult:
        return self._responses.pop(0)


async def test_agent_loop_emits_cell_traces_without_altering_tool_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace_file = tmp_path / "loop_trace.jsonl"
    monkeypatch.setenv("QUARTZ_TRACE_FILE", str(trace_file))

    ok_res = CellResult(ok=True, stdout="ok-line\n", stderr="", result=None)
    err_res = CellResult(ok=False, stdout="", stderr="Traceback...\nValueError: bad\n", result=None)
    kernel = _ScriptedKernel(tmp_path, [ok_res, err_res])
    provider = _TwoStepProvider()
    messages: list[dict[str, Any]] = [{"role": "user", "content": "run cells"}]

    sess = Session.create(tmp_path)
    sess.id = "sess-loop-42"
    observer = SimpleNamespace(
        run_id="run-99",
        on_status=lambda _s: None,
        on_text_delta=lambda _t: None,
        on_thinking_delta=lambda _t: None,
        on_tool_call=lambda _id, _c: None,
        on_tool_result=lambda _id, _r: None,
        on_compaction=lambda _r: None,
        on_bash_notice=lambda _n: None,
        on_steering=lambda _s: None,
        on_todo=lambda _t: None,
    )

    answer, out_messages, _ = await agent_loop(
        provider,  # type: ignore[arg-type]
        "test-model",
        "sys",
        messages,
        kernel,
        observer=observer,  # type: ignore[arg-type]
        stream=False,
        meter=False,
        todo_sink=sess,
    )

    assert answer == "Done."
    tool_msgs = [m for m in out_messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 2
    assert tool_msgs[0]["tool_call_id"] == "call_ok_1"
    assert tool_msgs[0]["content"] == ok_res.format_for_model()
    assert tool_msgs[1]["tool_call_id"] == "call_err_2"
    assert tool_msgs[1]["content"] == err_res.format_for_model()

    traces = read_cell_traces(trace_path=trace_file, limit=10)
    assert len(traces) == 2
    by_id = {t.cell_id: t for t in traces}

    t1 = by_id["call_ok_1"]
    assert t1.session_id == "sess-loop-42"
    assert t1.run_id == "run-99"
    assert t1.ok is True
    assert t1.error_type is None
    assert t1.helpers == ("read",)
    assert t1.stdout_preview == "ok-line"
    assert t1.stderr_preview == ""
    assert t1.duration_ms >= 0.0

    t2 = by_id["call_err_2"]
    assert t2.session_id == "sess-loop-42"
    assert t2.run_id == "run-99"
    assert t2.ok is False
    assert t2.error_type == "ValueError"
    assert t2.helpers == ("bash",)
    assert "ValueError: bad" in t2.stderr_preview
    assert t2.duration_ms >= 0.0


@pytest.mark.asyncio
async def test_exec_cell_reports_helper_calls_and_loop_skips_reparse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.kernel.exec_cell import eval_cell

    trace_file = tmp_path / "no_reparse.jsonl"
    monkeypatch.setenv("QUARTZ_TRACE_FILE", str(trace_file))

    def _fail_reparse(_code: str) -> tuple[str, ...]:
        raise AssertionError("extract_helper_calls must not be called when CellResult provides helper_calls")

    monkeypatch.setattr("quartz.core.loop.extract_helper_calls", _fail_reparse)

    frame = await eval_cell(
        cell_id="cell-h1",
        code="def f():\n    return read('a.py')\nx = 1 + 1\nx",
        namespace={"read": lambda _p: ""},
        base_cwd=tmp_path,
    )
    assert frame["ok"] is True
    assert frame["helper_calls"] == ["read"]

    precomputed = CellResult(ok=True, stdout="hi\n", stderr="", result=None, helper_calls=("rg", "read"))
    kernel = _ScriptedKernel(tmp_path, [precomputed])
    provider = _TwoStepProvider()
    sess = Session.create(tmp_path)
    observer = SimpleNamespace(
        run_id="run-pre",
        on_status=lambda _s: None,
        on_text_delta=lambda _t: None,
        on_thinking_delta=lambda _t: None,
        on_tool_call=lambda _id, _c: None,
        on_tool_result=lambda _id, _r: None,
        on_compaction=lambda _r: None,
        on_bash_notice=lambda _n: None,
        on_steering=lambda _s: None,
        on_todo=lambda _t: None,
    )
    # Use a single-cell provider so _responses has enough items.
    provider.calls = 0

    class _OneCellProvider:
        def __init__(self) -> None:
            self.calls = 0

        async def complete(self, model: str, messages: list[dict[str, Any]], **kwargs: Any) -> CompletionResult:
            self.calls += 1
            if self.calls == 1:
                return CompletionResult(
                    text="",
                    tool_calls=[
                        ToolCall(id="call_pre", name="ipython", arguments=json.dumps({"code": "read('x')"})),
                    ],
                    usage=Usage(input_tokens=5, output_tokens=2),
                )
            return CompletionResult(text="Done.", tool_calls=[], usage=Usage(input_tokens=5, output_tokens=2))

    await agent_loop(
        _OneCellProvider(),  # type: ignore[arg-type]
        "test-model",
        "sys",
        [{"role": "user", "content": "go"}],
        kernel,
        observer=observer,  # type: ignore[arg-type]
        stream=False,
        meter=False,
        todo_sink=sess,
    )
    traces = read_cell_traces(trace_path=trace_file, limit=5)
    assert len(traces) == 1
    assert traces[0].helpers == ("rg", "read")
