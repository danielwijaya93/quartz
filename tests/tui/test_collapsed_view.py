"""The collapsed turn view: reasoning is captured, never printed.

There is no expanded mode any more -- a turn reports how long it thought and one
chip per ipython cell, and `--verbose` is the only way to see the full transcript.
"""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from rich.console import Console

import quartz.tui.render as ui
from quartz.kernel.client import CellResult
from quartz.tui.render import BlockPrinter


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
    tracker.flush()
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


def _make_view(tracker: ui.TurnProgressTracker):
    from quartz.tui.turn_view import TuiTurnView

    rt = SimpleNamespace(plain_output=False, verbose=False, cell_history=[])
    return TuiTurnView(rt, tracker, ui.MarkdownBlockStreamer(tracker.printer.markdown))
