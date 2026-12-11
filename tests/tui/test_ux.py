"""Terminal UX: rendering, collapsed cells, completions, terminal sizing, Textual support.

Merged from `test_ux.py`, `test_collapsed_view.py`, `test_command_rendering.py`, `test_terminal_size.py`, `test_textual_support.py`, `test_completion.py`.
"""

from __future__ import annotations

import fcntl
import io
import os
import pty
import struct
import sys
import termios
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import RecordingObserver
from rich.console import Console

import quartz.cli.app as cli
import quartz.core.turn as turn
import quartz.tui.command_render as commands
import quartz.tui.render as render
import quartz.tui.render as ui
from quartz.core.commands import CommandResult
from quartz.core.loop import TurnUsage, agent_loop
from quartz.core.runtime import AgentRuntime
from quartz.core.session import Session
from quartz.kernel.client import CellResult, KernelClient
from quartz.tui.command_render import render_command_result
from quartz.tui.completion import CompletionEngine
from quartz.tui.render import BlockPrinter, MarkdownBlockStreamer, format_compact_cell_summary
from quartz.tui.textual_support import StdoutInlineMixin, inline_driver_class, mouse_enabled, terminal_size

# --- from test_ux.py ---

def test_compact_cell_summary() -> None:
    ok_res = CellResult(ok=True, stdout="line1\nline2\nline3\n", stderr="", result=None)
    s1 = format_compact_cell_summary(1, "x = 1\nprint('line1')\nprint('line2')", ok_res, 0.12)
    assert s1 == "· #1 · Run Python · 3 lines out · 0.12s"

    err_res = CellResult(ok=False, stdout="", stderr="Traceback...\nNameError: name 'foo' is not defined\n", result=None)
    s2 = format_compact_cell_summary(2, "foo", err_res, 0.04)
    assert s2 == "× #2 · Run Python · NameError: name 'foo' is not defined · 0.04s"


async def test_streaming_agent_loop_with_tool_call(tmp_path: Path) -> None:
    from quartz.providers.base import TextDelta, ToolCallDelta, Usage, UsageEvent

    class _FakeStream:
        def __init__(self, events) -> None:
            self._events = events

        async def __aiter__(self):
            for ev in self._events:
                yield ev

        async def aclose(self) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            pass

    class _FakeClient:
        def __init__(self) -> None:
            self.call_idx = 0

        async def stream(self, model, messages, tools=None, *, effort=None):
            del model, messages, tools, effort
            self.call_idx += 1
            usage = Usage(input_tokens=120, output_tokens=30)
            if self.call_idx == 1:
                return _FakeStream(
                    [
                        ToolCallDelta(index=0, id="tc1", name="ipython", arguments_delta='{"co'),
                        ToolCallDelta(index=0, arguments_delta='de": "6 * 7"}'),
                        UsageEvent(usage=usage),
                    ]
                )
            return _FakeStream(
                [
                    TextDelta(text="The answer "),
                    TextDelta(text="is 42."),
                    UsageEvent(usage=usage),
                ]
            )

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    observer = RecordingObserver()
    usage = TurnUsage()
    try:
        answer, msgs, pt = await agent_loop(
            _FakeClient(),  # type: ignore[arg-type]
            "fake-model",
            "sys",
            [{"role": "user", "content": "calc 6*7"}],
            kernel,
            stream=True,
            observer=observer,
            usage_stats=usage,
        )
        assert answer == "The answer is 42."
        assert observer.text_deltas == ["The answer ", "is 42."]
        assert "Thinking..." in observer.statuses
        assert "Running ipython..." in observer.statuses
        assert pt == 120
        assert usage.total_prompt_tokens == 240
        assert any(m.get("role") == "tool" and m.get("content") == "42" for m in msgs)
    finally:
        kernel.close()


async def test_keyboard_interrupt_preserves_valid_tool_history(tmp_path: Path) -> None:
    import pytest

    from quartz.providers.base import ToolCallDelta

    class _FakeStream:
        def __init__(self, events) -> None:
            self._events = events

        async def __aiter__(self):
            for ev in self._events:
                yield ev

        async def aclose(self) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            pass

    class _FakeClient:
        async def stream(self, model, messages, tools=None, *, effort=None):
            del model, messages, tools, effort
            return _FakeStream(
                [
                    ToolCallDelta(
                        index=0,
                        id="tc_int",
                        name="ipython",
                        arguments_delta='{"code": "while True: pass"}',
                    )
                ]
            )

    class _InterruptingKernel:
        def drain_events(self):
            return []

        async def exec_cell(self, code: str):
            raise KeyboardInterrupt()

        def interrupt(self):
            pass

    msgs: list[dict] = [{"role": "user", "content": "hang"}]
    with pytest.raises(KeyboardInterrupt):
        await agent_loop(
            _FakeClient(),  # type: ignore[arg-type]
            "fake-model",
            "sys",
            msgs,
            _InterruptingKernel(),  # type: ignore[arg-type]
            stream=True,
        )

    assert msgs[-1]["role"] == "tool"
    assert msgs[-1]["tool_call_id"] == "tc_int"
    assert msgs[-1]["content"] == "[interrupted by user]"


def test_markdown_block_streamer_respects_fences() -> None:
    emitted: list[str] = []
    streamer = MarkdownBlockStreamer(emitted.append)

    streamer.feed("# Title\n\nFirst para")
    assert emitted == ["# Title"]

    streamer.feed("graph.\n\n```python\na = 1\n\nb = 2\n```\n\nLast")
    assert emitted == [
        "# Title",
        "First paragraph.",
        "```python\na = 1\n\nb = 2\n```",
    ]

    streamer.flush()
    assert emitted[-1] == "Last"


async def test_agent_loop_forwards_reasoning_effort(tmp_path: Path) -> None:
    from quartz.providers.base import TextDelta

    captured_kwargs: dict = {}

    class _FakeStream:
        async def __aiter__(self):
            yield TextDelta(text="ok")

        async def aclose(self) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            pass

    class _FakeClient:
        async def stream(self, model, messages, tools=None, *, effort=None):
            del model, messages, tools
            captured_kwargs["effort"] = effort
            return _FakeStream()

    class _DummyKernel:
        def drain_events(self):
            return []

    ans, _, _ = await agent_loop(
        _FakeClient(),  # type: ignore[arg-type]
        "deepseek-flash",
        "sys",
        [{"role": "user", "content": "hi"}],
        _DummyKernel(),  # type: ignore[arg-type]
        stream=True,
        effort="max",
    )
    assert ans == "ok"
    assert captured_kwargs["effort"] == "max"


def _recording_console(width: int = 80) -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=width, force_terminal=False, color_system=None), buf


def _visible_lines(text: str) -> list[str]:
    return [line.rstrip() for line in text.rstrip("\n").split("\n")]


def test_block_printer_separates_markdown_blocks_with_one_blank_line() -> None:
    console, buf = _recording_console()
    printer = BlockPrinter(console)
    printer.reset()

    streamer = MarkdownBlockStreamer(printer.markdown)
    reply = (
        "Here's what I found.\n\n"
        "## Findings\n\n"
        "- Item one\n"
        "- Item two\n\n"
        "```python\n"
        "x = 1\n"
        "print(x)\n"
        "```\n\n"
        "Then I ran it:\n\n"
        "```\n"
        "1\n"
        "```\n\n"
        "That's the answer.\n"
    )
    for i in range(0, len(reply), 5):
        streamer.feed(reply[i : i + 5])
    streamer.flush()

    assert _visible_lines(buf.getvalue()) == [
        "Here's what I found.",
        "",
        "Findings",
        "",
        " • Item one",
        " • Item two",
        "",
        " x = 1",
        " print(x)",
        "",
        "Then I ran it:",
        "",
        " 1",
        "",
        "That's the answer.",
    ]


def test_block_printer_keeps_blank_lines_inside_code_fences() -> None:
    console, buf = _recording_console()
    printer = BlockPrinter(console)
    printer.reset()
    printer.markdown("Before.\n")

    streamer = MarkdownBlockStreamer(printer.markdown)
    streamer.feed("```python\na = 1\n\nb = 2\n```\n")
    streamer.flush()

    lines = _visible_lines(buf.getvalue())
    assert lines[0] == "Before."
    assert lines.count(" a = 1") == 1
    # the blank line inside the fence survives, and no double blanks are introduced
    assert lines[lines.index(" a = 1") + 1] == ""
    assert lines[lines.index(" a = 1") + 2] == " b = 2"
    assert "\n\n\n" not in buf.getvalue()


def test_printer_reset_starts_a_turn_without_leading_blank_line() -> None:
    console, buf = _recording_console()
    printer = BlockPrinter(console)
    printer.reset()
    printer.markdown("First block.")
    printer.reset()  # start of next turn; the prompt echo supplies the separation
    printer.markdown("Second block.")

    assert _visible_lines(buf.getvalue()) == ["First block.", "Second block."]


def test_cell_summary_chip_keeps_cell_index(monkeypatch: pytest.MonkeyPatch) -> None:
    console, buf = _recording_console()
    monkeypatch.setattr(ui, "printer", BlockPrinter(console))

    ui.printer.reset()
    ui.printer.markdown("Running a cell now.")
    cell_group = ui.CellGroupBuffer()
    cell_group.add(1, "print('hello')", CellResult(True, "hello\n", "", None), 0.01)
    cell_group.flush()

    lines = _visible_lines(buf.getvalue())
    assert lines == [
        "Running a cell now.",
        "",
        "· #1 · Run Python · hello · 0.01s",
    ]


def test_tool_result_panel_keeps_literal_brackets(monkeypatch: pytest.MonkeyPatch) -> None:
    console, buf = _recording_console()
    monkeypatch.setattr(ui, "printer", BlockPrinter(console))

    ui.printer.reset()
    ui._render_tool_result(
        CellResult(ok=False, stdout="", stderr="ValueError: bad [red]thing[/red] here", result=None)
    )

    out = buf.getvalue()
    assert "[red]thing[/red]" in out
    assert "[stderr]" in out


def test_grouped_cell_summary_single_and_multi() -> None:
    from quartz.tui.palette import active_palette

    palette = active_palette()
    single = ui.format_grouped_cell_summary(
        [(1, "x = 1", CellResult(True, "", "", None), 0.02)]
    )
    assert [r.plain for r in single.renderables] == [
        "· #1 · Run Python · no output · 0.02s"
    ]
    single_spans = [(single.renderables[0].plain[s.start : s.end], s.style) for s in single.renderables[0].spans]
    assert ("· ", palette.success) in single_spans
    assert ("Run Python", palette.primary) in single_spans

    multi = ui.format_grouped_cell_summary(
        [
            (1, "a = 1", CellResult(True, "", "", None), 0.10),
            (2, "b = 2", CellResult(True, "2\n", "", None), 0.25),
            (3, "c = 3", CellResult(True, "3\n", "", None), 0.15),
        ]
    )
    # Multi-cell groups aggregate by verb instead of one line per cell.
    assert [r.plain for r in multi.renderables] == [
        "● Ran 3 commands",
        "  3 cells · 0.50s",
    ]
    # The aggregated view is available directly under its own name too.
    aggregated = ui.format_aggregated_cell_summary(
        [
            (1, "read('a.py')", CellResult(True, "", "", None), 0.10),
            (2, "read('b.py')", CellResult(True, "", "", None), 0.10),
            (3, "edit('c.py', 'x', 'y')", CellResult(True, "", "", None), 0.10),
        ]
    )
    from rich.style import Style

    assert [r.plain for r in aggregated.renderables] == [
        "● Explored 2 files (a.py · b.py)",
        "● Edited 1 file (c.py)",
        "  3 cells · 0.30s",
    ]
    explore_spans = [
        (aggregated.renderables[0].plain[s.start : s.end], s.style)
        for s in aggregated.renderables[0].spans
    ]
    edit_spans = [
        (aggregated.renderables[1].plain[s.start : s.end], s.style)
        for s in aggregated.renderables[1].spans
    ]
    assert ("● Explored 2 files", Style(color=palette.accent.color)) in explore_spans
    assert (" (a.py · b.py)", "dim") in explore_spans
    assert ("● Edited 1 file", palette.success) in edit_spans
    assert (" (c.py)", "dim") in edit_spans
    # read, find, and list_dir merge into a single Explored bucket.
    merged_explore = ui.format_aggregated_cell_summary(
        [
            (1, "read('a.py')", CellResult(True, "", "", None), 0.10),
            (2, "rg('foo', 'src')", CellResult(True, "", "", None), 0.10),
            (3, "ls('src')", CellResult(True, "", "", None), 0.10),
        ]
    )
    explore_lines = [r.plain for r in merged_explore.renderables]
    assert len(explore_lines) == 2
    assert explore_lines[0].startswith("● Explored 3 files (")
    assert explore_lines[1] == "  3 cells · 0.30s"


def test_grouped_cell_summary_with_failure() -> None:
    from quartz.tui.palette import active_palette

    palette = active_palette()
    grouped = ui.format_grouped_cell_summary(
        [
            (1, "a = 1", CellResult(True, "", "", None), 0.10),
            (2, "1 / 0", CellResult(False, "", "ZeroDivisionError: division by zero", None), 0.05),
            (3, "b = 2", CellResult(True, "", "", None), 0.05),
        ]
    )
    plains = [r.plain for r in grouped.renderables]
    # Non-alarmist failure signaling: failure counts use warning (never red/error).
    assert plains == [
        "● Ran 3 commands 1 failed",
        "  3 cells · 0.20s · 1 failed",
    ]
    bucket_spans = [(grouped.renderables[0].plain[s.start : s.end], s.style) for s in grouped.renderables[0].spans]
    footer_spans = [(grouped.renderables[1].plain[s.start : s.end], s.style) for s in grouped.renderables[1].spans]
    assert ("● Ran 3 commands", palette.primary) in bucket_spans
    assert (" 1 failed", palette.warning) in bucket_spans
    assert ("1 failed", palette.warning) in footer_spans
    assert all(style != palette.error for _, style in bucket_spans + footer_spans)


def test_grouped_cell_summary_two_failures_count_reports_first_failure() -> None:
    from quartz.tui.palette import active_palette

    palette = active_palette()
    grouped = ui.format_grouped_cell_summary(
        [
            (1, "a = 1", CellResult(True, "", "", None), 0.10),
            (2, "1 / 0", CellResult(False, "", "ZeroDivisionError: division by zero", None), 0.05),
            (3, "b = 2", CellResult(True, "", "", None), 0.05),
            (4, "1 / 0", CellResult(False, "", "ValueError: bad", None), 0.04),
            (5, "c = 3", CellResult(True, "", "", None), 0.06),
        ]
    )
    plains = [r.plain for r in grouped.renderables]
    assert plains == [
        "● Ran 5 commands 2 failed",
        "  5 cells · 0.30s · 2 failed",
    ]
    bucket_spans = [(grouped.renderables[0].plain[s.start : s.end], s.style) for s in grouped.renderables[0].spans]
    footer_spans = [(grouped.renderables[1].plain[s.start : s.end], s.style) for s in grouped.renderables[1].spans]
    assert (" 2 failed", palette.warning) in bucket_spans
    assert ("2 failed", palette.warning) in footer_spans
    assert all(style != palette.error for _, style in bucket_spans + footer_spans)


def test_cell_group_buffer_flushes_once_per_run(monkeypatch: pytest.MonkeyPatch) -> None:
    console, buf = _recording_console()
    monkeypatch.setattr(ui, "printer", BlockPrinter(console))

    ui.printer.reset()
    group = ui.CellGroupBuffer()
    for i in range(1, 6):
        group.add(i, f"x = {i}", CellResult(True, "", "", None), 0.1)
    group.flush()
    ui.printer.markdown("Done.")

    assert _visible_lines(buf.getvalue()) == [
        "● Ran 5 commands",
        "  5 cells · 0.50s",
        "",
        "Done.",
    ]


def test_cell_group_buffer_chunking_every_five(monkeypatch: pytest.MonkeyPatch) -> None:
    # Historical name kept: the buffer no longer auto-chunks at five cells.
    # Replay boundaries (assistant text / user turns) call flush(), and each
    # flushed group renders as one aggregated block.
    console, buf = _recording_console()
    monkeypatch.setattr(ui, "printer", BlockPrinter(console))

    ui.printer.reset()
    group = ui.CellGroupBuffer(max_group_size=5)
    for i in range(1, 13):
        group.add(i, f"x = {i}", CellResult(True, "", "", None), 0.1)
    group.flush()

    lines = _visible_lines(buf.getvalue())
    assert lines == [
        "● Ran 12 commands",
        "  12 cells · 1.20s",
    ]


def test_action_classifier_single_and_combined() -> None:
    from quartz.kernel.intent import describe_cell_actions, describe_group_actions

    assert describe_cell_actions("import os\nos.listdir('.')") == "List directory and files"
    assert describe_cell_actions("bash('rg -n foo agent/')") == "Find files"
    assert describe_cell_actions("Path('a.py').read_text()") == "Read files"
    assert describe_cell_actions("Path('a.py').write_text('x')") == "Edit files"
    assert describe_cell_actions("mcp.github.get_issue(id=1)") == "Calling MCP"
    assert describe_cell_actions("bash('uv run pytest')") == "Run program or script"
    assert describe_cell_actions("x = 1 + 2") == "Run Python"

    # Multi-action in a single cell
    assert (
        describe_cell_actions("files = list(Path('.').rglob('*.py'))\ntext = files[0].read_text()")
        == "Find and Read files"
    )
    assert (
        describe_cell_actions("s = Path('a.py').read_text()\nPath('a.py').write_text(s)\nbash('uv run pytest')")
        == "Read files, Edit files, and Run script"
    )

    # Combined across grouped cells
    assert (
        describe_group_actions(["bash('rg foo')", "Path('a.py').read_text()"])
        == "Find and Read files"
    )


def test_cell_intent_sh_bash() -> None:
    from quartz.kernel.intent import describe_cell_intent

    assert describe_cell_intent("print(sh('uv run pytest -q'))") == "Run pytest"
    assert describe_cell_intent("bash('pytest -q')") == "Run pytest"
    assert describe_cell_intent("bash('python -m pytest tests/')") == "Run pytest"
    assert describe_cell_intent("sh('git log --oneline -5')") == "git log"
    assert describe_cell_intent("sh('gh pr list')") == "gh pr list"
    assert describe_cell_intent("sh('uv run ruff check')") == "Run ruff"
    assert describe_cell_intent("sh('cat agent/ui.py')") == "Read agent/ui.py"
    assert describe_cell_intent("sh('grep -rn foo agent/')") == 'Search "foo" in agent/'
    assert describe_cell_intent("sh('ls /tmp')") == "List /tmp"
    # Non-constant command: nothing identifiable.
    assert describe_cell_intent("sh(cmd_var)") == "Run Python"
    # SyntaxError fallback: sh()/bash() string args rescued via regex.
    assert describe_cell_intent("def broken(:\n    sh('pytest -q')") == "Run pytest"


def test_cell_intent_read_edit_write_helpers() -> None:
    from quartz.kernel.intent import describe_cell_intent

    assert describe_cell_intent("read('agent/ui.py', 200, 400)") == "Read agent/ui.py (200-400)"
    assert describe_cell_intent("read('agent/ui.py', start=200, end=400)") == "Read agent/ui.py (200-400)"
    assert describe_cell_intent("read('agent/ui.py', start=200)") == "Read agent/ui.py (from 200)"
    assert describe_cell_intent("read('agent/ui.py', 200)") == "Read agent/ui.py (from 200)"
    assert describe_cell_intent("read('agent/ui.py')") == "Read agent/ui.py"
    assert describe_cell_intent("read('agent/ui.py', 1, 50)") == "Read agent/ui.py"
    assert describe_cell_intent("print(read('agent/ui.py', 200, 400))") == "Read agent/ui.py (200-400)"
    assert describe_cell_intent("edit('agent/ui.py', 'a', 'b')") == "Edit agent/ui.py"
    assert describe_cell_intent("write('/tmp/x.py', 'hi')") == "Write /tmp/x.py"
    assert describe_cell_intent("view_image('/tmp/a.png')") == "View /tmp/a.png"
    assert describe_cell_intent("ls('.')") == "List"
    assert describe_cell_intent("ls('agent')") == "List agent"
    assert describe_cell_intent("find('*.py', 'src')") == "Find *.py in src"
    assert describe_cell_intent("find('*.py')") == "Find *.py"
    assert describe_cell_intent("rg('Spinner', 'agent')") == 'Search "Spinner" in agent'
    assert describe_cell_intent("rg('Spinner')") == 'Search "Spinner"'


def test_cell_intent_mcp_and_now() -> None:
    from quartz.kernel.intent import describe_cell_intent

    assert (
        describe_cell_intent("await mcp.exa.web_search_exa(query='S&P 500 level')")
        == "Web search: S&P 500 level"
    )
    assert describe_cell_intent("mcp.exa.web_fetch_exa(url='https://example.com/page?x=1')") == (
        "Fetch example.com/page"
    )
    assert describe_cell_intent("mcp.github.get_issue(id=1)") == "MCP github.get_issue"
    assert describe_cell_intent("now('America/New_York')") == "Check date/time"
    # now() loses to any real operation present.
    assert describe_cell_intent("print(now('UTC'))\nread('a.py')") == "Read a.py"


def test_cell_intent_boilerplate_and_combination() -> None:
    from quartz.kernel.intent import describe_cell_intent

    # Boilerplate only: imports, assignments, print wrappers, comments.
    assert describe_cell_intent("import subprocess") == "Run Python"
    assert describe_cell_intent("x = 1\nprint(x)") == "Run Python"
    assert describe_cell_intent("print('hello')") == "Run Python"
    assert describe_cell_intent("# just a comment\n") == "Run Python"
    assert describe_cell_intent("") == "Run Python"
    assert describe_cell_intent("def sh(cmd, timeout=20):\n    ...") == "Run Python"
    # The motivating case: boilerplate around a real shell op.
    assert describe_cell_intent("import subprocess\nprint(sh('uv run pytest -q'))") == "Run pytest"

    # Two ops combine with "·"; dedupe collapses repeats.
    assert describe_cell_intent("read('a.py')\nedit('b.py', 'x', 'y')") == "Read a.py · Edit b.py"
    assert describe_cell_intent("read('a.py')\nread('a.py')") == "Read a.py"

    # Three or more: first two plus "+N more".
    multi = "read('a.py')\nedit('b.py', 'x', 'y')\nwrite('c.py', 'z')\nrg('foo', 'agent')"
    assert describe_cell_intent(multi) == "Read a.py · Edit b.py · +2 more"
    assert describe_cell_intent("read('a.py')\nedit('b.py', 'x', 'y')\nwrite('c.py', 'z')") == (
        "Read a.py · Edit b.py · +1 more"
    )


def test_cell_intent_never_raises_and_truncates() -> None:
    from quartz.kernel.intent import describe_cell_intent

    for bad in ["", " ", "(((", "\x00\x01", "read(", "sh(unclosed", "mcp.."]:
        assert isinstance(describe_cell_intent(bad), str)
        assert describe_cell_intent(bad)

    long_label = describe_cell_intent(
        "read('/very/long/path/that/keeps/going/and/going/agent/some_module.py', 200, 400)"
    )
    assert len(long_label) <= 60
    assert long_label.endswith("…")


def test_short_path_collapses_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: Path("/home/tester")))
    assert cli._short_path("/home/tester") == "~"
    assert cli._short_path("/home/tester/project/sub") == "~/project/sub"
    assert cli._short_path(Path("/home/tester/project")) == "~/project"
    assert cli._short_path("/home/tester2/project") == "/home/tester2/project"
    assert cli._short_path("/opt/data") == "/opt/data"


def test_format_turn_timing_and_duration() -> None:
    assert ui._fmt_duration(0.42) == "0.4s"
    assert ui._fmt_duration(7.1) == "7s"
    assert ui._fmt_duration(72.0) == "1m 12s"
    assert ui._format_turn_timing(7.0, 7.0, 1) == "7s · total 7s (1 turn)"
    assert ui._format_turn_timing(12.2, 72.0, 3) == "12s · total 1m 12s (3 turns)"
    assert ui.format_tok_per_sec(200, 2.0) == "100 tok/s"
    assert ui.format_tok_per_sec(9, 2.0) == "4.5 tok/s"
    assert ui.format_tok_per_sec(0, 2.0) is None
    assert ui.format_tok_per_sec(200, 0.0) is None


def test_format_thought_duration_and_stopwatch() -> None:
    assert ui._fmt_thought_duration(0.2) == "<1 second"
    assert ui._fmt_thought_duration(1.0) == "1 second"
    assert ui._fmt_thought_duration(2.4) == "2 seconds"
    assert ui._fmt_thought_duration(60.0) == "1 minute"
    assert ui._fmt_thought_duration(90.0) == "1 minute 30 seconds"
    assert ui._fmt_thought_duration(121.0) == "2 minutes 1 second"

    assert ui._fmt_stopwatch(0.4) == "0s"
    assert ui._fmt_stopwatch(5.9) == "5s"
    assert ui._fmt_stopwatch(90.2) == "1m 30s"


async def test_run_turn_thought_line_separate_from_grouped_cells(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    monkeypatch.setattr(ui, "console", test_console)
    monkeypatch.setattr(ui, "printer", test_printer)

    async def _fake_agent_loop(*args, **kwargs):
        observer = kwargs["observer"]

        observer.on_status("Thinking...")
        observer.on_status(None)
        observer.on_tool_call("tc_1", "x = 1")
        observer.on_status("Running ipython...")
        observer.on_tool_result("tc_1", CellResult(ok=True, stdout="", stderr="", result=None))
        observer.on_status(None)

        observer.on_status("Thinking...")
        observer.on_status(None)
        observer.on_tool_call("tc_2", "y = 2")
        observer.on_status("Running ipython...")
        observer.on_tool_result("tc_2", CellResult(ok=True, stdout="", stderr="", result=None))
        observer.on_status(None)

        observer.on_status("Thinking...")
        observer.on_status(None)
        observer.on_text_delta("All done.")
        return "All done.", [], 10

    monkeypatch.setattr(turn, "agent_loop", _fake_agent_loop)

    rt = AgentRuntime(
        cwd=tmp_path,
        kernel=object(),  # type: ignore[arg-type]
        client=object(),
        provider_name="openai",
        model="gpt-5",
        effort="",
        system_prompt="",
        active_session=object(),  # type: ignore[arg-type]
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=100_000,
        compact_reserve_tokens=8_000,
        keep_recent_tokens=2_000,
        verbose=False,
        plain_output=False,
        headless=True,
    )
    await cli._run_turn(rt)

    lines = [ln.strip() for ln in buf.getvalue().splitlines() if ln.strip()]
    assert lines[0] == "All done."
    assert lines[1].startswith("Thought for ")
    # Both cells collapse into one verb-bucketed line plus the cells footer.
    assert lines[2] == "● Ran 2 commands"
    assert lines[3].startswith("2 cells · ")


async def test_run_turn_matches_out_of_order_tool_call_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    test_console, _ = _recording_console()
    test_printer = BlockPrinter(test_console)
    monkeypatch.setattr(ui, "console", test_console)
    monkeypatch.setattr(ui, "printer", test_printer)

    async def _fake_agent_loop(*args, **kwargs):
        observer = kwargs["observer"]
        observer.on_tool_call("tc_first", "first_code = 1")
        observer.on_tool_call("tc_second", "second_code = 2")
        # Return results in reverse order
        observer.on_tool_result("tc_second", CellResult(ok=True, stdout="two\n", stderr="", result=None))
        observer.on_tool_result("tc_first", CellResult(ok=True, stdout="one\n", stderr="", result=None))
        return "Done.", [], 10

    monkeypatch.setattr(turn, "agent_loop", _fake_agent_loop)
    rt = AgentRuntime(
        cwd=tmp_path,
        kernel=object(),  # type: ignore[arg-type]
        client=object(),  # type: ignore[arg-type]
        provider_name="openai",
        model="gpt-5",
        effort="",
        system_prompt="",
        active_session=object(),  # type: ignore[arg-type]
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=100_000,
        compact_reserve_tokens=8_000,
        keep_recent_tokens=2_000,
        verbose=False,
        plain_output=False,
        headless=True,
    )
    await cli._run_turn(rt)
    assert len(rt.cell_history) == 2
    assert rt.cell_history[0][0] == "second_code = 2"
    assert rt.cell_history[0][1].stdout == "two\n"
    assert rt.cell_history[1][0] == "first_code = 1"
    assert rt.cell_history[1][1].stdout == "one\n"


def test_turn_progress_tracker_in_progress_and_collapsing() -> None:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    test_printer.reset()

    tracker = ui.TurnProgressTracker(test_console, test_printer)

    tracker.start_thinking()
    grp1 = tracker._render_group()
    assert len(grp1.renderables) == 1

    tracker.start_tool("read('agent/loop.py')")
    grp2 = tracker._render_group()
    assert len(grp2.renderables) == 2
    assert "Thought for " in grp2.renderables[0].plain
    assert "Read agent/loop.py... " in grp2.renderables[1].plain
    assert grp2.renderables[1].plain[0] in ui._SPINNER_FRAMES

    tracker.add_tool_result(1, "read('agent/loop.py')", CellResult(ok=True, stdout="content\n", stderr="", result=None), 0.05)
    grp3 = tracker._render_group()
    assert len(grp3.renderables) == 2
    assert "Thought for " in grp3.renderables[0].plain
    # Single unprinted cell keeps its compact chip (nested Group).
    assert "· #1 · Read agent/loop.py" in grp3.renderables[1].renderables[0].plain

    tracker.start_thinking()
    grp4 = tracker._render_group()
    assert len(grp4.renderables) == 3
    assert "Thought for " in grp4.renderables[0].plain
    assert "· #1 · Read agent/loop.py" in grp4.renderables[1].renderables[0].plain
    assert "Thinking... " in grp4.renderables[2].plain
    assert grp4.renderables[2].plain[0] in ui._SPINNER_FRAMES

    tracker.start_tool("edit('agent/cli.py', 'a', 'b')")
    grp5 = tracker._render_group()
    # Live view: the completed cell shows as its compact chip under the
    # thought lines, then the active-tool spinner. (Aggregation kicks in
    # once a second cell completes; see grp6 below.)
    assert len(grp5.renderables) == 3
    assert "Thought for " in grp5.renderables[0].plain
    assert "· #1 · Read agent/loop.py" in grp5.renderables[1].renderables[0].plain
    assert "Edit agent/cli.py... " in grp5.renderables[2].plain
    assert grp5.renderables[2].plain[0] in ui._SPINNER_FRAMES

    tracker.add_tool_result(2, "edit('agent/cli.py', 'a', 'b')", CellResult(ok=True, stdout="ok\n", stderr="", result=None), 0.04)
    grp6 = tracker._render_group()
    # Consecutive thought intervals now consolidate into a single total line,
    # and the two unprinted cells aggregate into one nested group.
    assert len(grp6.renderables) == 2
    assert "Thought for " in grp6.renderables[0].plain
    assert "Explored 1 file (agent/loop.py)" in grp6.renderables[1].renderables[0].plain

    # Refresh (narration boundary) must not commit anything permanently.
    tracker.refresh()
    assert buf.getvalue() == ""
    tracker.commit()
    test_printer.markdown("Final answer text.")

    raw_lines = buf.getvalue().splitlines()
    assert raw_lines[0].startswith("Thought for ")
    assert raw_lines[1] == "● Explored 1 file (agent/loop.py)"
    assert raw_lines[2] == "● Edited 1 file (agent/cli.py)"
    assert raw_lines[3] == "  2 cells · 0.09s"
    assert raw_lines[4] == ""
    assert raw_lines[5].startswith("Final answer text.")


def test_turn_progress_tracker_conversational_no_tools() -> None:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    test_printer.reset()

    tracker = ui.TurnProgressTracker(test_console, test_printer)
    tracker.start_thinking()
    tracker.stop_thinking()
    tracker.commit()
    test_printer.markdown("Hello! How can I help?")

    raw_lines = buf.getvalue().splitlines()
    assert raw_lines[0].startswith("Thought for ")
    assert raw_lines[1] == ""
    assert raw_lines[2].startswith("Hello! How can I help?")


def test_turn_progress_tracker_with_tool_failure() -> None:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    test_printer.reset()

    tracker = ui.TurnProgressTracker(test_console, test_printer)
    tracker.start_thinking()
    tracker.start_tool("1 / 0")
    tracker.add_tool_result(1, "1 / 0", CellResult(ok=False, stdout="", stderr="ZeroDivisionError", result=None), 0.02)
    tracker.commit()

    raw_lines = buf.getvalue().splitlines()
    assert raw_lines[0].startswith("Thought for ")
    assert raw_lines[1].startswith("× #1 · Run Python")
    assert "ZeroDivisionError" in raw_lines[1]


def test_turn_progress_tracker_chunking_every_five() -> None:
    # Historical name kept: neither chunking nor per-narration commits exist.
    # A long turn buffers every cell, the live snapshot stays one rolling
    # block, and exactly one aggregated block commits at turn end.
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    test_printer.reset()

    tracker = ui.TurnProgressTracker(test_console, test_printer, chunk_size=5)

    for i in range(1, 13):
        tracker.start_thinking()
        tracker.start_tool(f"x = {i}")
        tracker.add_tool_result(i, f"x = {i}", CellResult(ok=True, stdout="", stderr="", result=None), 0.05)
        tracker.refresh()
        assert buf.getvalue() == ""
        assert len(tracker.tool_entries) == i

    tracker.commit()
    assert len(tracker.tool_entries) == 12

    lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    thought_lines = [ln for ln in lines if ln.startswith("Thought for ")]
    assert len(thought_lines) == 1
    assert any("Ran 12 commands" in ln for ln in lines)
    assert any(ln.strip().startswith("12 cells") for ln in lines)

    # Repeated commit/refresh must not duplicate the block.
    curr_len = len(buf.getvalue())
    tracker.commit()
    tracker.flush()
    assert len(buf.getvalue()) == curr_len


def test_todo_panel_renders_pinned_steps() -> None:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    test_printer.reset()
    tracker = ui.TurnProgressTracker(test_console, test_printer)

    tracker.set_todos(
        [
            {"text": "done step", "status": "completed"},
            {"text": "explore", "status": "active"},
            {"text": "next step", "status": "pending"},
        ]
    )
    from rich.style import Style

    from quartz.tui.palette import active_palette

    palette = active_palette()
    renderables = list(tracker._render_group().renderables)
    plains = [getattr(r, "plain", "") for r in renderables]
    assert "1/3 steps" in plains
    assert "  ✓ done step" in plains
    assert "  ● explore" in plains
    assert "  ○ next step" in plains

    header, done_line, active_line, pending_line = renderables[:4]
    assert [(header.plain[s.start : s.end], s.style) for s in header.spans] == [
        ("1/3", Style(color=palette.accent.color)),
        (" steps", "dim"),
    ]
    assert [(done_line.plain[s.start : s.end], s.style) for s in done_line.spans] == [
        ("✓ ", palette.success),
        ("done step", "dim"),
    ]
    assert active_line.style == palette.warning
    assert [(pending_line.plain[s.start : s.end], s.style) for s in pending_line.spans] == [
        ("○ ", "dim"),
    ]

    tracker.set_todos([])
    plains = [getattr(r, "plain", "") for r in tracker._render_group().renderables]
    assert not any("steps" in p for p in plains)


def test_turn_progress_renders_steering_above_todos() -> None:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    tracker = ui.TurnProgressTracker(test_console, test_printer)
    tracker.set_todos([{"text": "step 1", "status": "active"}])
    tracker.add_steering_message("pivot now")
    plains = [getattr(r, "plain", "") for r in tracker._render_group().renderables]
    steer_idx = next(i for i, p in enumerate(plains) if "[steering · pending]" in p)
    todo_idx = next(i for i, p in enumerate(plains) if "0/1 steps" in p)
    assert steer_idx < todo_idx


def test_turn_view_reset_skips_completed_persisted_todos() -> None:
    from types import SimpleNamespace

    from quartz.tui.turn_view import make_turn_view

    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    tracker = ui.TurnProgressTracker(test_console, test_printer)

    done_rt = SimpleNamespace(
        plain_output=False,
        verbose=False,
        active_session=SimpleNamespace(
            todos=[
                {"text": "a", "status": "completed"},
                {"text": "b", "status": "completed"},
            ]
        ),
    )
    view = make_turn_view(done_rt, tracker=tracker)  # type: ignore[arg-type]
    view.reset()
    assert tracker.todos == []

    partial_rt = SimpleNamespace(
        plain_output=False,
        verbose=False,
        active_session=SimpleNamespace(
            todos=[
                {"text": "a", "status": "completed"},
                {"text": "b", "status": "active"},
            ]
        ),
    )
    view2 = make_turn_view(partial_rt, tracker=tracker)  # type: ignore[arg-type]
    view2.reset()
    assert len(tracker.todos) == 2


def test_tracker_tick_caches_summary_and_skips_when_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    renders: list[Any] = []
    tracker = ui.TurnProgressTracker(test_console, test_printer, live_renderer=renders.append)
    tracker.add_tool_result(1, "read('a.py')", CellResult(ok=True, stdout="", stderr="", result=None), 0.1)
    tracker.add_tool_result(2, "read('b.py')", CellResult(ok=True, stdout="", stderr="", result=None), 0.1)

    calls = 0
    orig = ui.format_aggregated_cell_summary

    def _counting_summary(entries: Any) -> Any:
        nonlocal calls
        calls += 1
        return orig(entries)

    monkeypatch.setattr(ui, "format_aggregated_cell_summary", _counting_summary)

    # Idle tick (no active thinking or tool): should be a complete no-op.
    renders_before = len(renders)
    tracker.tick()
    assert len(renders) == renders_before
    assert calls == 0

    # Active spinner ticks reuse the cached summary instead of re-aggregating.
    tracker.start_thinking()
    for _ in range(5):
        tracker.tick()
    assert calls == 0
    tracker.close()


def test_turn_view_finish_does_not_split_multiparagraph_answer() -> None:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    test_printer.reset()
    tracker = ui.TurnProgressTracker(test_console, test_printer, live_renderer=lambda _: None)
    view = _make_view(tracker)

    view.on_status("Thinking...")
    view.on_tool_call("tc-1", "x = 1")
    view.on_tool_result("tc-1", CellResult(ok=True, stdout="", stderr="", result=None))
    view.on_text_delta("First paragraph.\n\nSecond paragraph.")
    view.finish()

    out = buf.getvalue()
    assert out.index("First paragraph.") < out.index("Second paragraph.") < out.index("Thought for ")


def test_narration_never_commits_progress_blocks() -> None:
    # Regression for the expanding-scrollback bug: streamed narration used
    # to flush (permanently print) a thought/tool block per segment. Under
    # the snapshot model, text deltas only refresh the live dock; exactly
    # one block commits at finish.
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    test_printer.reset()
    live: list[Any] = []
    tracker = ui.TurnProgressTracker(test_console, test_printer, live_renderer=lambda g: live.append(g))
    view = _make_view(tracker)

    for i in range(1, 6):
        view.on_status("Thinking...")
        view.on_tool_call(f"tc-{i}", f"x = {i}")
        view.on_tool_result(
            f"tc-{i}", CellResult(ok=True, stdout="", stderr="", result=None)
        )
        view.on_text_delta(f"narration {i} ")
        # No permanent progress block may appear before finish.
        assert "Thought for " not in buf.getvalue()
        assert "cells ·" not in buf.getvalue()

    view.finish()

    out = buf.getvalue()
    assert out.count("Thought for ") == 1
    assert "Ran 5 commands" in out
    assert "5 cells" in out
    # Narration itself was streamed exactly once each.
    for i in range(1, 6):
        assert f"narration {i}" in out


def test_turn_progress_tracker_interactive_steering() -> None:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    test_printer.reset()

    tracker = ui.TurnProgressTracker(test_console, test_printer)
    tracker.start_thinking()

    # User presses Enter -> steering message
    tracker.add_steering_message("Actually check logs")
    grp2 = tracker._render_group()
    plain_texts2 = [getattr(r, "plain", getattr(getattr(r, "text", None), "plain", "")) for r in grp2.renderables]
    assert any("[steering · pending] Actually check logs" in t for t in plain_texts2)
    assert not any("▌ " in t for t in plain_texts2)

    # Steering drained
    tracker.clear_steering_messages()
    grp3 = tracker._render_group()
    plain_texts3 = [getattr(r, "plain", getattr(getattr(r, "text", None), "plain", "")) for r in grp3.renderables]
    assert not any("[steering]" in t for t in plain_texts3)

    tracker.close()


def test_block_printer_lifecycle_hooks() -> None:
    from rich.text import Text

    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=80)
    printer = BlockPrinter(test_console)

    events: list[str] = []
    printer.before_print = lambda: events.append("before")
    printer.after_print = lambda: events.append("after")

    printer.markdown("Hello world")
    assert events == ["before", "after"]

    printer.block(Text("Another block"))
    assert events == ["before", "after", "before", "after"]


def test_wrap_safe_gutter_and_user_prompt_at_width_52(monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.tui.render import _render_gutter_block, render_user_prompt

    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=52, color_system=None)
    test_printer = BlockPrinter(test_console)
    monkeypatch.setattr(ui, "printer", test_printer)

    from quartz.tui.palette import active_palette

    long_prompt = "Please inspect the repository structure and explain how the kernel worker communicates over IPC."
    rendered_prompt = render_user_prompt(long_prompt, width=52)
    prompt_lines = rendered_prompt.plain.splitlines()
    assert len(prompt_lines) >= 2
    assert prompt_lines[0].startswith("❯ ")
    assert all(ln.startswith("  ") for ln in prompt_lines[1:])
    assert all(len(ln) <= 52 for ln in prompt_lines)

    multiline_prompt = render_user_prompt("First line\nSecond line\n\nFourth line", width=52)
    assert multiline_prompt.plain == "❯ First line\n  Second line\n  \n  Fourth line"

    accent = active_palette().accent
    assert rendered_prompt.spans
    assert all(span.style == accent for span in rendered_prompt.spans)

    long_notice = "Background task finished with a very long diagnostic message that must wrap cleanly inside the gutter."
    _render_gutter_block("notice", long_notice, width=52)
    gutter_lines = buf.getvalue().rstrip("\n").splitlines()
    assert len(gutter_lines) >= 2
    for ln in gutter_lines:
        assert ln.startswith("│ ")
        assert len(ln) <= 52


def test_faithful_session_replay_and_ui_meta_persistence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.core.session import Session
    from quartz.tui.replay import _replay_session

    sess = Session.create(tmp_path, sessions_dir=tmp_path)
    msgs = [
        {"role": "user", "content": "Run a failing cell"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "tc_1", "type": "function", "function": {"name": "ipython", "arguments": '{"code": "1 / 0"}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "tc_1", "content": "ZeroDivisionError"},
        {"role": "user", "content": "Try something else instead"},
        {"role": "assistant", "content": "Done!"},
    ]
    sess.record_cell_meta("tc_1", ok=False, duration_s=1.25)
    sess.record_steering(3)
    sess.save_messages(msgs)
    sess.save_ui_meta()

    # Ensure messages themselves were not polluted with ui_meta
    assert all("ui_meta" not in m for m in msgs)

    loaded, loaded_msgs = Session.load(sess.id, sessions_dir=tmp_path)
    assert loaded.cell_meta == {"tc_1": {"ok": False, "duration_s": 1.25}}
    assert loaded.steering_indices == {3}

    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=100, color_system=None)
    monkeypatch.setattr(ui, "printer", BlockPrinter(test_console))

    cell_history: list[Any] = []
    _replay_session(
        loaded_msgs,
        cell_history,
        verbose=False,
        cell_meta=loaded.cell_meta,
        steering_indices=loaded.steering_indices,
    )
    out = buf.getvalue()
    assert "❯ Run a failing cell" in out
    assert "> Run a failing cell" not in out
    assert "× #1 · Run Python" in out
    assert "1.25s" in out
    assert "[steering] Try something else instead" in out
    assert "Done!" in out


def test_help_includes_keybindings() -> None:
    from quartz.core.commands import COMMAND_REGISTRY

    help_text = COMMAND_REGISTRY.format_help()
    assert "Keybindings:" in help_text
    assert "Ctrl+J" in help_text
    assert "Esc" in help_text


def test_spinner_frame_unit() -> None:
    assert ui._spinner_frame(0.0) == ui._SPINNER_FRAMES[0]
    assert ui._spinner_frame(0.09) == ui._SPINNER_FRAMES[1]
    assert ui._spinner_frame(-3.5) == ui._SPINNER_FRAMES[0]
    # wrap-around: 10 intervals of 0.08s -> back to frame 0
    assert ui._spinner_frame(0.80) == ui._SPINNER_FRAMES[0]
    assert ui._spinner_frame(0.80 + 0.09) == ui._SPINNER_FRAMES[1]
    # custom interval
    assert ui._spinner_frame(0.10, interval=0.05) == ui._SPINNER_FRAMES[2]


def test_turn_progress_tracker_spinner_animates(monkeypatch: pytest.MonkeyPatch) -> None:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    test_printer.reset()

    tracker = ui.TurnProgressTracker(test_console, test_printer)
    clock = [1000.0]
    monkeypatch.setattr(ui.time, "monotonic", lambda: clock[0])

    tracker.start_thinking()
    grp_a = tracker._render_group()
    assert len(grp_a.renderables) == 1
    frame_a = grp_a.renderables[0].plain[0]
    assert frame_a in ui._SPINNER_FRAMES
    assert "Thinking... " in grp_a.renderables[0].plain

    clock[0] += 0.09
    grp_b = tracker._render_group()
    frame_b = grp_b.renderables[0].plain[0]
    assert frame_b in ui._SPINNER_FRAMES
    assert frame_b != frame_a

    # Tool spinner also animates and now shows elapsed
    tracker.start_tool("read('agent/loop.py')")
    clock[0] += 0.09
    grp_c = tracker._render_group()
    tool_line = grp_c.renderables[-1].plain
    assert tool_line[0] in ui._SPINNER_FRAMES
    assert "Read agent/loop.py... " in tool_line
    frame_c = tool_line[0]
    clock[0] += 0.09
    grp_d = tracker._render_group()
    assert grp_d.renderables[-1].plain[0] != frame_c
    assert grp_d.renderables[-1].plain[0] in ui._SPINNER_FRAMES

    tracker.close()


# --- from test_collapsed_view.py ---

def _printer(buf: io.StringIO) -> BlockPrinter:
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    test_printer.reset()
    return test_printer


def _tracker(buf: io.StringIO, **kwargs) -> ui.TurnProgressTracker:
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)
    test_printer.reset()
    return ui.TurnProgressTracker(test_console, test_printer, **kwargs)


def test_turn_reports_thought_duration_and_one_chip_per_cell() -> None:
    buf = io.StringIO()
    tracker = _tracker(buf)
    tracker.start_thinking()
    tracker.start_tool("read('agent/loop.py')")
    tracker.add_tool_result(
        1, "read('agent/loop.py')", CellResult(ok=True, stdout="content\n", stderr="", result=None), 0.05
    )
    tracker.refresh()
    assert buf.getvalue() == ""
    tracker.commit()
    out = buf.getvalue()
    assert "Thought for " in out
    assert "· #1 · Read agent/loop.py" in out


def test_reasoning_never_reaches_the_printer(monkeypatch: pytest.MonkeyPatch) -> None:
    buf = io.StringIO()
    test_printer = _printer(buf)
    monkeypatch.setattr(ui, "printer", test_printer)
    tracker = _tracker(buf)
    view = _make_view(tracker)
    view.on_thinking_delta("secret plan")
    view.on_status(None)
    view.finish()
    assert "secret plan" not in buf.getvalue()
    # Captured all the same: it is persisted with the assistant message.
    assert "".join(view.turn_reasoning) == "secret plan"


def test_replay_skips_reasoning(monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.tui.replay import _replay_session

    buf = io.StringIO()
    test_printer = _printer(buf)
    monkeypatch.setattr(ui, "printer", test_printer)
    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "hello",
            "reasoning": "debug reasoning",
            "tool_calls": [
                {
                    "id": "tc1",
                    "type": "function",
                    "function": {"name": "ipython", "arguments": "{\"code\": \"print(1)\"}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "tc1", "content": "1"},
    ]
    _replay_session(messages, [])
    out = buf.getvalue()
    assert "debug reasoning" not in out
    assert "hello" in out
    assert "· #1 · Run Python" in out


def test_async_replay_matches_sync_output(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from quartz.tui.replay import _areplay_session, _replay_session

    messages = [
        {"role": "user", "content": "Run a failing cell"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "tc_1", "type": "function", "function": {"name": "ipython", "arguments": '{"code": "1 / 0"}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "tc_1", "content": "ZeroDivisionError"},
        {"role": "user", "content": "Done?"},
        {"role": "assistant", "content": "Done!"},
    ]
    meta = {"tc_1": {"ok": False, "duration_s": 1.25}}

    buf = io.StringIO()
    monkeypatch.setattr(ui, "printer", _printer(buf))
    sync_hist: list[Any] = []
    _replay_session(messages, sync_hist, verbose=False, cell_meta=meta)
    sync_out = buf.getvalue()

    buf.truncate(0)
    buf.seek(0)
    async_hist: list[Any] = []
    asyncio.run(_areplay_session(messages, async_hist, verbose=False, cell_meta=meta))
    assert buf.getvalue() == sync_out
    assert len(async_hist) == len(sync_hist) == 1


def test_async_replay_yields_to_the_loop_between_slices(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from quartz.tui.replay import _areplay_session

    buf = io.StringIO()
    monkeypatch.setattr(ui, "printer", _printer(buf))
    messages = []
    for i in range(200):
        messages.append({"role": "user", "content": f"question {i}"})
        messages.append({"role": "assistant", "content": f"answer {i}"})

    async def run() -> list[int]:
        ticks: list[int] = []

        async def ticker() -> None:
            for _ in range(50):
                await asyncio.sleep(0)
                ticks.append(1)

        replay_task = asyncio.create_task(_areplay_session(messages, []))
        tick_task = asyncio.create_task(ticker())
        await asyncio.gather(replay_task, tick_task)
        return ticks

    ticks = asyncio.run(run())
    # The ticker interleaved with the replay slices instead of starving until
    # the whole session had painted.
    assert len(ticks) == 50
    assert "answer 199" in buf.getvalue()


def _make_view(tracker: ui.TurnProgressTracker):
    from quartz.tui.turn_view import TuiTurnView

    rt = SimpleNamespace(plain_output=False, verbose=False, cell_history=[])
    return TuiTurnView(rt, tracker, ui.MarkdownBlockStreamer(tracker.printer.markdown))


# --- from test_command_rendering.py ---

@pytest.fixture()
def output(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    monkeypatch.setattr(render, "console", test_console)
    monkeypatch.setattr(render, "printer", BlockPrinter(test_console))
    return buf


def _make_rt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentRuntime:
    monkeypatch.setenv("SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    return AgentRuntime(
        cwd=tmp_path,
        kernel=SimpleNamespace(dirty=False),  # type: ignore[arg-type]
        client=SimpleNamespace(),  # type: ignore[arg-type]
        provider_name="deepseek",
        model="deepseek-flash",
        effort="high",
        system_prompt="You are helpful.",
        active_session=Session.create(tmp_path),
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=128_000,
        compact_reserve_tokens=16_384,
        keep_recent_tokens=32_000,
        verbose=False,
        plain_output=True,
        headless=True,
    )


def test_text_with_a_title_is_a_panel(output: io.StringIO) -> None:
    render_command_result(CommandResult.text("reserve_tokens: 16,384", title="Settings"))
    drawn = output.getvalue()
    assert "Settings" in drawn
    assert "reserve_tokens: 16,384" in drawn
    assert "╭" in drawn, "a titled text result is framed, as /settings and /prompt always were"


def test_text_without_a_title_is_bare_prose(output: io.StringIO) -> None:
    render_command_result(CommandResult.text("Last context:  0 / 128,000 (0.0%)"))
    drawn = output.getvalue()
    assert "Last context:" in drawn
    assert "╭" not in drawn, "/usage prints bare, not in a frame"


def test_list_draws_one_line_per_item(output: io.StringIO) -> None:
    render_command_result(
        CommandResult.listing([{"name": "total", "type": "int"}, {"name": "path", "type": "Path"}])
    )
    drawn = output.getvalue()
    assert "name: total · type: int" in drawn
    assert "name: path · type: Path" in drawn


def test_list_keeps_its_trailing_prose(output: io.StringIO) -> None:
    render_command_result(CommandResult.listing([{"name": "bash"}], body="Warning: zap shadows"))
    drawn = output.getvalue()
    assert "Warning: zap shadows" in drawn
    assert "name: bash" in drawn


def test_error_is_red_and_keeps_the_usage_hint(output: io.StringIO) -> None:
    render_command_result(
        CommandResult.error("Invalid value 'abc'.", body="Usage: /settings progress <n>")
    )
    drawn = output.getvalue()
    assert "Invalid value 'abc'." in drawn
    assert "Usage: /settings progress <n>" in drawn


def test_error_does_not_render_user_input_as_markup(output: io.StringIO) -> None:
    """A stray bracket in an argument is a character, not a style."""
    render_command_result(CommandResult.error("Unknown settings argument '[red]bogus'."))
    drawn = output.getvalue()
    assert "[red]bogus" in drawn


def test_settings_renderer_frames_the_show_and_styles_the_save(output: io.StringIO) -> None:
    rt = SimpleNamespace()
    commands._render_settings(rt, CommandResult.text("reserve_tokens: 16,384", title="Settings"))
    framed = output.getvalue()
    assert "╭" in framed and "reserve_tokens: 16,384" in framed

    output.truncate(0)
    output.seek(0)
    commands._render_settings(rt, CommandResult.text("Saved. reserve_tokens = 32,768."))
    plain = output.getvalue()
    assert "Saved. reserve_tokens = 32,768." in plain
    assert "╭" not in plain, "a confirmation is one line, not a card"


def test_settings_error_prints_the_usage_on_its_own_line(output: io.StringIO) -> None:
    rt = SimpleNamespace()
    commands._render_settings(
        rt, CommandResult.error("Invalid value 'abc'.", body="Usage: /settings reserve <tokens>")
    )
    drawn = output.getvalue()
    assert "Invalid value 'abc'." in drawn
    assert "Usage: /settings reserve <tokens>" in drawn


def test_compact_renderer_draws_the_compaction_line_then_the_size(
    output: io.StringIO,
) -> None:
    rt = SimpleNamespace()
    commands._render_compact(
        rt,
        CommandResult(
            kind="text",
            body="Context is now ~120 tokens.",
            items=[
                {
                    "reason": "summarized",
                    "summarized": 4,
                    "kept": 2,
                    "cleared": 0,
                    "tokens_before": 900,
                    "tokens_after": 120,
                }
            ],
        ),
    )
    drawn = output.getvalue()
    assert "· compact · summarized 4 older messages · kept 2 recent" in drawn
    assert "Context is now ~120 tokens." in drawn


def test_compact_renderer_handles_nothing_to_do(output: io.StringIO) -> None:
    commands._render_compact(SimpleNamespace(), CommandResult.text("Nothing to compact yet."))
    assert "Nothing to compact yet." in output.getvalue()


def test_jobs_renderer_labels_each_job(output: io.StringIO) -> None:
    commands._render_jobs(
        SimpleNamespace(),
        CommandResult.listing([{"pid": 42, "command": "pytest -q", "elapsed_s": 3.5}]),
    )
    drawn = output.getvalue()
    assert "pid 42" in drawn
    assert "pytest -q" in drawn
    assert "3s" in drawn


def test_jobs_renderer_says_when_nothing_is_running(output: io.StringIO) -> None:
    commands._render_jobs(SimpleNamespace(), CommandResult.text("No background jobs running."))
    assert "No background jobs running." in output.getvalue()


def test_help_renderer_prints_the_shared_help_text(output: io.StringIO) -> None:
    commands._render_help(SimpleNamespace(), CommandResult.text("Keybindings:\n  Esc  Abort"))
    drawn = output.getvalue()
    assert "Keybindings:" in drawn
    assert "Esc" in drawn


# --- from test_terminal_size.py ---

def _tty_with_size(columns: int, lines: int) -> Any:
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", lines, columns, 0, 0))
    return master, slave, os.fdopen(slave, "w", buffering=1)


def test_terminal_size_ignores_columns_env_when_a_tty_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    master, _slave, stream = _tty_with_size(33, 11)
    monkeypatch.setenv("COLUMNS", "99")
    monkeypatch.setenv("LINES", "77")
    monkeypatch.setattr("sys.__stdout__", stream)
    try:
        assert terminal_size() == (33, 11)
    finally:
        stream.close()
        os.close(master)


def test_terminal_size_falls_back_to_env_without_a_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.__stdout__", None)
    monkeypatch.setenv("COLUMNS", "72")
    monkeypatch.setenv("LINES", "30")
    assert terminal_size() == (72, 30)


def test_inline_driver_reports_the_tty_size(monkeypatch: pytest.MonkeyPatch) -> None:
    driver_cls = inline_driver_class()
    assert driver_cls is not None
    monkeypatch.setattr("quartz.tui.textual_support.terminal_size", lambda: (91, 41))
    # Called unbound: the override must not read the COLUMNS-first shutil path.
    assert driver_cls._get_terminal_size(None) == (91, 41)  # ty: ignore[unresolved-attribute]


# --- from test_textual_support.py ---

def test_inline_driver_class_subclasses_the_linux_driver() -> None:
    driver_class = inline_driver_class()
    if sys.platform == "win32" or sys.__stdout__ is None:
        assert driver_class is None
        return
    from textual.drivers.linux_inline_driver import LinuxInlineDriver

    assert driver_class is not None
    assert issubclass(driver_class, LinuxInlineDriver)
    assert driver_class is not LinuxInlineDriver


def test_mouse_is_opt_in(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("QUARTZ_MOUSE", raising=False)
    assert mouse_enabled() is False
    monkeypatch.setenv("QUARTZ_MOUSE", "on")
    assert mouse_enabled() is True
    monkeypatch.setenv("QUARTZ_MOUSE", "0")
    assert mouse_enabled() is False


def test_inline_apps_use_the_stdout_mixin() -> None:
    from quartz.tui.textual_dock import TextualDock
    from quartz.tui.textual_modals import _ModalHost

    assert issubclass(TextualDock, StdoutInlineMixin)
    assert issubclass(_ModalHost, StdoutInlineMixin)


async def test_inline_driver_paints_to_stdout() -> None:
    if sys.platform == "win32" or sys.__stdout__ is None or sys.__stdin__ is None:
        return
    from quartz.tui.textual_modals import OptionPicker, _ModalHost

    host = _ModalHost(OptionPicker("Pick", [("a", "A")]))
    driver = host._build_driver(False, True, False, (80, 24))
    assert driver._file is sys.__stdout__


# --- from test_completion.py ---

def test_slash_command_autocomplete(tmp_path: Path) -> None:
    engine = CompletionEngine(tmp_path)
    assert [c.value for c in engine.complete("/co")] == ["/continue", "/compact"]

    all_commands = [c.value for c in engine.complete("/")]
    assert "/helpers" in all_commands
    assert "/usage" in all_commands
    # A command that is gone must not still be offered.
    assert "/expand" not in all_commands


def test_at_file_autocomplete(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "ignored.py").write_text("", encoding="utf-8")

    engine = CompletionEngine(tmp_path)
    values = [c.value for c in engine.complete("check @app")]
    assert "@src/app.py" in values
    assert not any("ignored.py" in v for v in values)


def test_no_completion_for_plain_prose(tmp_path: Path) -> None:
    engine = CompletionEngine(tmp_path)
    assert engine.complete("just some words") == []
    assert engine.complete("") == []
