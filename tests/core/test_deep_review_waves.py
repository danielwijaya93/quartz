"""Regression tests for deep review waves 1-3 across core, kernel, providers, CLI, and TUI."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.text import Text

from quartz.core.commands.registry import COMMAND_REGISTRY, CommandResult
from quartz.core.commands.session_cmds import cmd_jobs, switch_session
from quartz.core.loop import TurnUsage
from quartz.core.prompt import build_system_prompt
from quartz.core.runtime import AgentRuntime
from quartz.core.session import Session
from quartz.errors import SessionLockedError
from quartz.kernel.client import KernelClient
from quartz.kernel.fake import FakeKernel
from quartz.kernel.helpers import read
from quartz.kernel.session_index import SessionIndex
from quartz.providers.openai import OpenAIProvider
from quartz.providers.registry import provider_request_headers
from quartz.storage.db import QuartzDB
from quartz.tui.completion import CompletionEngine
from quartz.tui.dock_input_flow import DockInputFlowMixin
from quartz.tui.native_editor import TextBuffer
from quartz.tui.native_keys import KeyEvent
from quartz.tui.native_renderer import CommandOutputWindow, format_divider_text
from quartz.tui.native_screens import NativeTurnInspectorModal
from quartz.tui.render import MarkdownBlockStreamer
from quartz.tui.turn_progress import TurnProgressTracker
from quartz.tui.turn_view import TuiTurnView


def test_openai_prepare_messages_strips_display_reasoning_only() -> None:
    provider = OpenAIProvider(api_key="test-key")
    msgs = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "hello",
            "reasoning": "display-only duplicate",
            "reasoning_content": "provider-native reasoning",
            "reasoning_details": [{"type": "reasoning.text", "text": "keep"}],
        },
    ]
    prepared = provider._prepare_messages(msgs)
    assert "reasoning" not in prepared[1]
    assert prepared[1]["reasoning_content"] == "provider-native reasoning"
    assert prepared[1]["reasoning_details"] == [{"type": "reasoning.text", "text": "keep"}]
    # Original list untouched
    assert msgs[1]["reasoning"] == "display-only duplicate"


def test_opencode_go_session_header_binds_to_session_id() -> None:
    headers = provider_request_headers("opencode-go", session_id="sess-123")
    assert headers.get("x-opencode-session") == "quartz-sess-123"


def test_system_prompt_places_scratch_at_end_for_prefix_caching(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("Follow repo rules.", encoding="utf-8")
    s1 = tmp_path / "scratch-1"
    s2 = tmp_path / "scratch-2"
    p1 = build_system_prompt(tmp_path, scratch_dir=s1)
    p2 = build_system_prompt(tmp_path, scratch_dir=s2)
    assert f"Scratch: `{s1}`" in p1
    assert p1.index("Follow repo rules.") < p1.index(f"Scratch: `{s1}`")
    # Everything before "## Session" is identical across sessions in the same repo
    assert p1.split("## Session")[0] == p2.split("## Session")[0]


def test_read_default_mode_reports_remaining_lines(tmp_path: Path) -> None:
    sample = tmp_path / "big.py"
    sample.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 21)) + "\n", encoding="utf-8")
    chunk = read(sample, start=1, end=5)
    assert "1: line_1 = 1" in chunk
    assert "5: line_5 = 5" in chunk
    assert "15 more lines" in chunk
    assert "start=6" in chunk


def test_session_index_searches_renamed_title_and_detects_new_files(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    db = QuartzDB(tmp_path / "index.db")
    try:
        idx = SessionIndex(db)
        s1 = Session.create(tmp_path, sessions_dir=sessions_dir)
        s1.save_messages([{"role": "user", "content": "initial question"}])
        s1.set_name("oauth-pkce-fix")
        idx.sync_dir(sessions_dir)

        hits = idx.search(sessions_dir, "oauth-pkce-fix")
        assert any(h["sessionId"] == s1.id for h in hits)

        # Create a brand new session file as another process would
        s2 = Session.create(tmp_path, sessions_dir=sessions_dir)
        s2.save_messages([{"role": "user", "content": "cross terminal work"}])
        listed = idx.list_for_cwd(sessions_dir, tmp_path)
        assert any(item["id"] == s2.id for item in listed)
    finally:
        db.close()


def test_switch_session_swaps_lock_and_preserves_kernel(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    s1 = Session.create(tmp_path, sessions_dir=sessions_dir)
    s1.save_messages([{"role": "user", "content": "one"}])
    s2 = Session.create(tmp_path, sessions_dir=sessions_dir)
    s2.save_messages([{"role": "user", "content": "two"}])

    restarted: list[bool] = []
    kernel = FakeKernel(tmp_path)
    orig_restart = kernel.restart

    def _track_restart() -> None:
        restarted.append(True)
        orig_restart()

    kernel.restart = _track_restart  # type: ignore[method-assign]
    rt = AgentRuntime(
        cwd=tmp_path,
        kernel=kernel,
        client=SimpleNamespace(),  # type: ignore[arg-type]
        provider_name="openai",
        model="gpt-4.1",
        effort="medium",
        system_prompt="sys",
        active_session=s1,
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=128_000,
        compact_reserve_tokens=8_000,
        keep_recent_tokens=12_000,
    )
    lock1 = s1.acquire_lock()
    rt.attach_session_lock(lock1)
    try:
        # Hold an external lock on s2 -> switch must fail cleanly and keep lock1
        external_lock = s2.acquire_lock()
        try:
            with pytest.raises(SessionLockedError):
                asyncio.run(switch_session(rt, s2.id))
            assert rt.active_session.id == s1.id
        finally:
            external_lock.release()

        # Now switch succeeds, releases s1 lock, acquires s2 lock, and does NOT restart kernel
        asyncio.run(switch_session(rt, s2.id))
        assert rt.active_session.id == s2.id
        assert restarted == []
        assert not s1.is_locked()
        assert s2.is_locked()
    finally:
        rt.release_session_lock()
        assert not s2.is_locked()


def test_cmd_jobs_tail_and_kill(tmp_path: Path) -> None:
    killed: list[int | str] = []
    fake_kernel = SimpleNamespace(
        running_bash_jobs=list,
        bash_tail=lambda pid, n: f"tail:{pid}:{n}",
        kill_bash=lambda pid: (killed.append(pid), {"ok": True})[1],
    )
    rt = SimpleNamespace(kernel=fake_kernel)
    res_tail = cmd_jobs(rt, "tail 42 25")  # type: ignore[arg-type]
    assert isinstance(res_tail, CommandResult)
    assert "tail:42:25" in res_tail.body
    res_kill = cmd_jobs(rt, "kill 42")  # type: ignore[arg-type]
    assert isinstance(res_kill, CommandResult)
    assert killed == [42]


def test_cmd_verbose_and_diff(tmp_path: Path) -> None:
    rt = SimpleNamespace(verbose=False, cwd=tmp_path)
    cmd_v = COMMAND_REGISTRY.get("/verbose")
    assert cmd_v is not None and cmd_v.handler is not None
    res_on = cmd_v.handler(rt, "on")
    assert rt.verbose is True
    assert isinstance(res_on, CommandResult)
    res_toggle = cmd_v.handler(rt, "")
    assert rt.verbose is False
    assert isinstance(res_toggle, CommandResult)


def test_tui_turn_view_surfaces_retry_status_and_streaming_preview() -> None:
    from rich.console import Console

    live_snapshots: list[Any] = []
    printer = SimpleNamespace(markdown=lambda _b: None, after_print=None, reset=lambda: None)
    tracker = TurnProgressTracker(
        Console(width=80),
        printer,
        live_renderer=live_snapshots.append,
    )
    rt = SimpleNamespace(plain_output=False, verbose=False, cell_history=[], active_session=SimpleNamespace(todos=[]))
    md = MarkdownBlockStreamer(printer.markdown)
    view = TuiTurnView(rt, tracker, md)  # type: ignore[arg-type]

    view.on_status("Rate limited; retrying in 2.0s...")
    assert tracker.active_status_label == "Rate limited; retrying in 2.0s..."
    assert live_snapshots[-1] is not None

    view.on_text_delta("```python\nprint(1)\n")
    assert "print(1)" in tracker.streaming_preview
    view.on_status(None)
    assert tracker.active_status_label is None


def test_editor_visual_up_down_and_undo() -> None:
    buf = TextBuffer("hello world this is a long single logical line that wraps")
    # Wrapped at width 15 -> multiple visual rows; move_up_visual stays inside line
    assert buf.move_up_visual(15) is True
    assert buf.cursor_location[0] == 0
    assert buf.cursor_location[1] < len(buf.text)

    buf.insert("XYZ")
    assert "XYZ" in buf.text
    assert buf.undo() is True
    assert "XYZ" not in buf.text


def test_divider_shows_submit_mode_and_attachments() -> None:
    div = format_divider_text(width=80, submit_mode="queue", turn_running=True, attachments=2).plain
    assert "2 attachments" in div
    assert "Enter: queue (Ctrl+Q)" in div


def test_scroll_command_output_does_not_hijack_when_not_scrollable() -> None:
    import threading

    class _DummyDock(DockInputFlowMixin):
        def __init__(self) -> None:
            self._lock = threading.RLock()
            self._command_output = [Text("Saved theme.")]
            self._command_output_scroll_offset = 0
            self._last_frame = SimpleNamespace(
                command_output_window=CommandOutputWindow(total_lines=1, content_budget=10, scroll_offset=0),
            )

        @property
        def has_command_output(self) -> bool:
            return True

        def _invalidate(self) -> None:
            pass

    dock = _DummyDock()
    assert dock.scroll_command_output("up") is False
    assert dock.scroll_command_output("down") is False


def test_completion_fuzzy_subsequence_match(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "native_dock.py").write_text("", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "notes.md").write_text("", encoding="utf-8")
    engine = CompletionEngine(tmp_path)
    hits = [c.value for c in engine.complete("@ndock")]
    assert "@src/native_dock.py" in hits


def test_turn_inspector_modal_renders_cells() -> None:
    cell = SimpleNamespace(ok=True, stdout="hello\n", stderr="", result="42")
    rt = SimpleNamespace(cell_history=[("print('hello')\n42", cell, 0.12)])
    modal = NativeTurnInspectorModal(rt)
    lines, _ = modal.render(80)
    joined = "\n".join(lines)
    assert "Cell #1" in joined
    assert "hello" in joined
    modal.handle_event(KeyEvent("escape"))


@pytest.mark.asyncio
async def test_kernel_timeout_captures_partial_stdout(tmp_path: Path) -> None:
    kc = KernelClient(cwd=tmp_path)
    await kc.astart()
    try:
        res = await kc.exec_cell(
            "import time\nprint('before-hang-marker', flush=True)\ntime.sleep(5)\n",
            timeout=0.6,
        )
        assert res.ok is False
        assert "TimeoutError" in res.stderr
        assert "before-hang-marker" in res.stdout
    finally:
        kc.close()
