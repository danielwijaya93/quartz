"""The NativeDock: layout, status wake, inline images, banner."""

from __future__ import annotations

import asyncio
import io
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from rich.console import Console, Group
from rich.text import Text

from quartz.core.images import ImageAttachment
from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.core.runtime import AgentRuntime as _CLIRuntime
from quartz.kernel.client import KernelClient
from quartz.tui.banner import BannerState, _fmt_k, _git_branch, format_banner_plain, format_banner_text
from quartz.tui.completion import CompletionEngine
from quartz.tui.history import FileHistory
from quartz.tui.images import (
    InlineImage,
    detect_image_protocol,
    image_sequence,
    iterm2_sequence,
    kitty_sequence,
    preview_renderable,
)
from quartz.tui.native_dock import NativeDock
from quartz.tui.native_keys import KeyEvent
from quartz.tui.native_modals import NativeOptionPicker
from quartz.tui.native_renderer import InlineRenderer, build_bg_jobs_renderable, render_rich_lines


def _make_runtime(tmp_path: Path, *, plain_output: bool = False) -> _CLIRuntime:
    kernel = SimpleNamespace(
        running_bash_jobs=list,
        has_pending_events=lambda: False,
        close=lambda: None,
    )
    session = SimpleNamespace(id="sess-test", name=None)
    return _CLIRuntime(
        cwd=tmp_path,
        kernel=kernel,  # type: ignore[arg-type]
        client=None,  # type: ignore[arg-type]
        provider_name="openai",
        model="gpt-5",
        effort="high",
        system_prompt="",
        active_session=session,  # type: ignore[arg-type]
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=128_000,
        compact_reserve_tokens=10_000,
        keep_recent_tokens=10_000,
        verbose=False,
        plain_output=plain_output,
        headless=False,
    )


def _new_dock(tmp_path: Path, *, width: int = 100, height: int = 30) -> tuple[NativeDock, io.StringIO]:
    rt = _make_runtime(tmp_path)
    stream = io.StringIO()
    dock = NativeDock(rt, history_path=tmp_path / "history", stream=stream, size_fn=lambda: (width, height))
    return dock, stream


def test_dock_renders_composer_between_two_dividers(tmp_path: Path) -> None:
    dock, _ = _new_dock(tmp_path, width=80)
    lines, cursor = dock.render_frame()
    assert cursor is not None
    assert len(lines) == 4
    assert "─" in lines[0]
    assert "❯" in lines[1]
    assert "─" in lines[2]
    assert "gpt-5" in lines[3]
    assert "high" in lines[3]
    assert "ctx" not in lines[3]


def test_enter_submits_and_records_history(tmp_path: Path) -> None:
    dock, _ = _new_dock(tmp_path)
    submitted: list[str] = []
    dock._launch_worker = lambda fn: submitted.append("launched")  # type: ignore[assignment]
    for ch in "hello":
        dock.dispatch_event(KeyEvent(ch, text=ch))
    dock.dispatch_event(KeyEvent("enter"))
    assert dock.input.text == ""
    assert submitted == ["launched"]
    assert dock._history.prev("") == "hello"


def test_completion_popup_and_tab_applies(tmp_path: Path) -> None:
    dock, _ = _new_dock(tmp_path)
    dock._engine = CompletionEngine(tmp_path, {"/help": "Show help", "/helpers": "List helpers"})
    for ch in "/he":
        dock.dispatch_event(KeyEvent(ch, text=ch))
    assert dock.completions_visible()
    dock.dispatch_event(KeyEvent("tab"))
    assert dock.input.text == "/help"
    assert not dock.completions_visible()


def test_tab_accepts_highlighted_completion(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("")
    (tmp_path / "src" / "apple.py").write_text("")
    dock, _ = _new_dock(tmp_path)
    dock._engine = CompletionEngine(tmp_path, {})
    for ch in "look at @app":
        dock.dispatch_event(KeyEvent(ch, text=ch))
    assert dock.completions_visible()
    dock.dispatch_event(KeyEvent("down"))
    dock.dispatch_event(KeyEvent("down"))
    dock.dispatch_event(KeyEvent("tab"))
    assert dock.input.text == "look at @src/apple.py"
    assert not dock.completions_visible()


def test_tab_without_selection_accepts_top_completion(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("")
    dock, _ = _new_dock(tmp_path)
    dock._engine = CompletionEngine(tmp_path, {})
    for ch in "@ap":
        dock.dispatch_event(KeyEvent(ch, text=ch))
    assert dock.completions_visible()
    dock.dispatch_event(KeyEvent("tab"))
    assert dock.input.text == "@app.py"
    assert not dock.completions_visible()


def test_up_down_cycle_and_tab_completes_then_enter_submits(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("")
    (tmp_path / "apple.py").write_text("")
    dock, _ = _new_dock(tmp_path)
    dock._engine = CompletionEngine(tmp_path, {})
    submitted: list[str] = []
    dock._launch_worker = lambda fn: submitted.append("launched")  # type: ignore[assignment]
    for ch in "see @ap":
        dock.dispatch_event(KeyEvent(ch, text=ch))
    dock.dispatch_event(KeyEvent("up"))
    dock.dispatch_event(KeyEvent("tab"))
    assert dock.input.text == "see @apple.py"
    dock.dispatch_event(KeyEvent("enter"))
    assert submitted == ["launched"]
    assert dock.input.text == ""


def test_tab_without_popup_is_a_noop(tmp_path: Path) -> None:
    dock, _ = _new_dock(tmp_path)
    for ch in "hello":
        dock.dispatch_event(KeyEvent(ch, text=ch))
    dock.dispatch_event(KeyEvent("tab"))
    assert dock.input.text == "hello"


def test_shift_tab_is_unbound_in_composer(tmp_path: Path) -> None:
    dock, _ = _new_dock(tmp_path)
    dock._engine = CompletionEngine(tmp_path, {"/help": "Show help", "/helpers": "List helpers"})
    for ch in "/he":
        dock.dispatch_event(KeyEvent(ch, text=ch))
    assert dock.completions_visible()
    dock.dispatch_event(KeyEvent("shift+tab"))
    assert dock.input.text == "/he"
    assert dock._completions.selected is None


def test_backslash_enter_inserts_newline(tmp_path: Path) -> None:
    dock, _ = _new_dock(tmp_path)
    for ch in "line1\\":
        dock.dispatch_event(KeyEvent(ch, text=ch))
    dock.dispatch_event(KeyEvent("enter"))
    for ch in "line2":
        dock.dispatch_event(KeyEvent(ch, text=ch))
    assert dock.input.text == "line1\nline2"


def test_ctrl_c_clears_draft_then_exits(tmp_path: Path) -> None:
    dock, _ = _new_dock(tmp_path)
    exited: list[bool] = []
    dock.exit = lambda *a, **k: exited.append(True)  # type: ignore[assignment]
    dock.dispatch_event(KeyEvent("x", text="x"))
    dock.dispatch_event(KeyEvent("ctrl+c"))
    assert dock.input.text == ""
    assert exited == []
    dock.dispatch_event(KeyEvent("ctrl+c"))
    assert exited == [True]


def test_history_up_and_down_restore_draft(tmp_path: Path) -> None:
    dock, _ = _new_dock(tmp_path)
    dock._history.append("older")
    for ch in "draft":
        dock.dispatch_event(KeyEvent(ch, text=ch))
    dock.dispatch_event(KeyEvent("up"))
    assert dock.input.text == "older"
    dock.dispatch_event(KeyEvent("down"))
    assert dock.input.text == "draft"


async def test_ask_pushes_modal_and_returns_choice(tmp_path: Path) -> None:
    dock, _ = _new_dock(tmp_path)
    dock._loop = asyncio.get_running_loop()
    task = asyncio.create_task(dock.ask(NativeOptionPicker("Pick", [("a", "A"), ("b", "B")])))
    await asyncio.sleep(0)
    assert dock.modal_open
    dock.dispatch_event(KeyEvent("down"))
    dock.dispatch_event(KeyEvent("enter"))
    assert await task == "b"
    assert not dock.modal_open


def test_progress_pane_does_not_clip_todo_list_at_ten_rows(tmp_path: Path) -> None:
    dock, _ = _new_dock(tmp_path, width=100)
    rows = [Text(f"summary {i}") for i in range(7)] + [
        Text("0/4 steps"),
        Text("  ● step 1"),
        Text("  ○ step 2"),
        Text("  ○ step 3"),
        Text("  ○ step 4"),
    ]
    dock.set_live_renderable(Group(*rows))
    lines, _ = dock.render_frame()
    joined = "\n".join(lines)
    assert "summary 0" in joined
    assert "0/4 steps" in joined
    assert "step 4" in joined


def test_rebuild_scrollback_clears_and_rerenders_at_new_width() -> None:
    stream = io.StringIO()
    renderer = InlineRenderer(stream)
    renderer.paint(["dock"], (0, 0), width=100)
    renderer.queue_renderable(Text("alpha beta gamma delta epsilon zeta eta theta iota kappa"), width=100)
    renderer.queue_raw("raw line")
    assert renderer.rebuild_scrollback(30) is True
    out = stream.getvalue()
    assert "\x1b[3J\x1b[2J\x1b[H" in out
    assert "alpha beta" in out
    assert "raw line" in out
    assert renderer.rebuild_scrollback(30) is False


def test_paint_width_change_erases_below_even_when_line_count_unchanged() -> None:
    stream = io.StringIO()
    renderer = InlineRenderer(stream)
    renderer.paint(["─" * 140, "❯ ", "banner wide"], (1, 2), width=140, height=30)
    stream.seek(0)
    stream.truncate(0)

    renderer.paint(["─" * 70, "❯ ", "banner narrow"], (1, 2), width=70, height=30)
    out = stream.getvalue()
    assert "\x1b[J" in out
    assert "banner narrow" in out


def test_rebuild_scrollback_still_runs_after_intermediate_paint_at_new_width() -> None:
    stream = io.StringIO()
    renderer = InlineRenderer(stream)
    renderer.paint(["dock"], (0, 0), width=140, height=40)
    renderer.queue_renderable(Text("alpha beta gamma delta epsilon"), width=140)
    # Simulate a tick painting at the new width during the 80ms SIGWINCH debounce.
    renderer.paint(["dock"], (0, 0), width=73, height=40)
    stream.seek(0)
    stream.truncate(0)

    assert renderer.rebuild_scrollback(73) is True
    assert "\x1b[3J\x1b[2J\x1b[H" in stream.getvalue()
    assert renderer.rebuild_scrollback(73) is False


def test_height_only_resize_repaints_bg_jobs_and_banner_below_prompt(tmp_path: Path) -> None:
    dims = [48, 40]
    rt = _make_runtime(tmp_path)
    stream = io.StringIO()
    dock = NativeDock(rt, history_path=tmp_path / "history", stream=stream, size_fn=lambda: (dims[0], dims[1]))
    dock._bg_count = 2
    dock._bg_jobs = [
        {"kind": "cron", "description": "every 10 minutes", "started_at": 1_700_000_000.0},
        {"kind": "bash", "command": "uv run python bench_runner_final.py", "started_at": 1_700_000_100.0},
    ]
    dock._paint_now()
    stream.seek(0)
    stream.truncate(0)

    # Soft keyboard opens: height shrinks, width unchanged.
    dims[1] = 20
    dock._on_resize()
    out = stream.getvalue()
    assert "\x1b[3J" not in out
    assert "cron (every 10 minutes)" in out
    assert "uv run python bench" in out
    assert "gpt-5" in out
    assert "\x1b[J" in out

    # Soft keyboard closes: height grows back, even a plain _paint_now() repaints.
    stream.seek(0)
    stream.truncate(0)
    dims[1] = 40
    dock._paint_now()
    out2 = stream.getvalue()
    assert "cron (every 10 minutes)" in out2
    assert "gpt-5" in out2


def test_build_bg_jobs_renderable_fits_narrow_mobile_width() -> None:
    jobs = [
        {"kind": "cron", "description": "every 10 minutes", "started_at": 1_700_000_000.0},
        {"kind": "bash", "command": "uv run python /home/user/.quartz/scratch/bench.py", "started_at": 1_700_000_100.0},
    ]
    for width in (20, 28, 40):
        renderable = build_bg_jobs_renderable(jobs, width)
        assert renderable is not None
        lines = [line for line in render_rich_lines(renderable, width) if line]
        assert len(lines) == 2


def test_history_file_is_prompt_toolkit_compatible(tmp_path: Path) -> None:
    path = tmp_path / "history"
    path.write_text("\n# 2024-01-01 00:00:00\n+first line\n+second line\n\n# 2024-01-02\n+later\n")
    history = FileHistory(path)
    entries = history.load()
    assert entries == ["later", "first line\nsecond line"]
    history.append("new entry")
    assert FileHistory(path).load()[0] == "new entry"


def test_completion_engine_slash_and_at(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("")
    engine = CompletionEngine(tmp_path, {"/help": "Show help", "/helpers": "Helpers"})
    slash = engine.complete("/he")
    assert [c.value for c in slash] == ["/help", "/helpers"]
    assert slash[0].start == 0
    files = engine.complete("look at @app")
    assert [c.value for c in files] == ["@src/app.py"]
    assert files[0].start == len("look at ")


def test_completion_prewarm_fills_cache_off_caller_thread(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("")
    engine = CompletionEngine(tmp_path, {"/help": "Show help"})
    engine.prewarm()
    # Join the warm thread by polling the cache rather than sleeping blindly.
    deadline = time.monotonic() + 5.0
    while engine._files_cache is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert engine._files_cache == ["src/app.py"]
    # After prewarm, "@" completion is served from the warm cache.
    assert [c.value for c in engine.complete("look at @app")] == ["@src/app.py"]


def test_completion_prewarm_is_single_flight_and_idempotent(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("")
    engine = CompletionEngine(tmp_path, {})
    engine.prewarm()
    engine.prewarm()
    deadline = time.monotonic() + 5.0
    while engine._warming and time.monotonic() < deadline:
        time.sleep(0.01)
    engine.prewarm()  # warm and fresh: stays a no-op, must not raise or hang
    assert engine.complete("see @app")


def test_completion_stale_cache_served_while_refreshing(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("")
    engine = CompletionEngine(tmp_path, {})
    assert engine.complete("look at @app")
    (tmp_path / "src" / "other.py").write_text("")
    engine._files_cache_ts = time.monotonic() - engine._cache_ttl_s - 1
    # Stale listing is returned immediately; the refresh lands in the background.
    assert [c.value for c in engine.complete("look at @app")] == ["@src/app.py"]
    deadline = time.monotonic() + 5.0
    while engine._warming and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "src/other.py" in engine._files_cache  # type: ignore[arg-type]


def test_completion_complete_nonblocking_while_prewarm_blocked(tmp_path: Path, monkeypatch) -> None:
    import quartz.tui.completion as comp_mod

    gate = threading.Event()
    ready = threading.Event()
    orig = comp_mod._iter_workspace_files

    def _blocked_walk(cwd: Path, limit: int = 2000) -> list[str]:
        gate.wait(timeout=2.0)
        return ["src/app.py"]

    monkeypatch.setattr(comp_mod, "_iter_workspace_files", _blocked_walk)
    engine = CompletionEngine(tmp_path, {}, on_ready=ready.set)
    engine.prewarm()
    t0 = time.monotonic()
    res = engine.complete("look at @app")
    elapsed_ms = (time.monotonic() - t0) * 1000
    assert res == []
    assert elapsed_ms < 5.0, f"complete() blocked for {elapsed_ms:.2f} ms while prewarm was running"

    gate.set()
    assert ready.wait(timeout=2.0)
    assert [c.value for c in engine.complete("look at @app")] == ["@src/app.py"]
    monkeypatch.setattr(comp_mod, "_iter_workspace_files", orig)


# --- from test_dock_status_wake.py ---


def _dock(rt: AgentRuntime) -> NativeDock:
    """A dock with only the state the watcher loop touches, no Textual app."""
    dock = NativeDock.__new__(NativeDock)
    dock.rt = rt
    dock._lock = threading.RLock()
    dock._worker_lock = asyncio.Lock()
    dock._stop_event = asyncio.Event()
    dock._turn_running = False
    dock._aborting = False
    dock._live_renderable = None
    dock._transient_status = None
    dock._bg_jobs = []
    dock._bg_count = 0
    dock._invalidate = lambda: None  # type: ignore[assignment]
    dock._refresh_bg_count = lambda: None  # type: ignore[assignment]
    dock._notify = lambda *a, **k: None  # type: ignore[assignment]
    return dock


def _runtime(kernel: KernelClient, tmp_path: Path) -> AgentRuntime:
    return AgentRuntime(
        cwd=tmp_path,
        kernel=kernel,
        client=None,  # type: ignore[arg-type]
        provider_name="test",
        model="m",
        effort=None,
        system_prompt="",
        active_session=None,  # type: ignore[arg-type]
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=100_000,
        compact_reserve_tokens=10_000,
        keep_recent_tokens=10_000,
        verbose=False,
        plain_output=True,
        headless=False,
    )


async def _run_watcher(dock: NativeDock, turns: list[str], *, seconds: float = 1.0) -> None:
    """Run the (endless) watcher loop as an asyncio task for a bounded moment, then stop it."""
    assert dock._stop_event is not None
    stop_event = dock._stop_event

    async def fake_turn() -> None:
        turns.append("turn")
        stop_event.set()

    dock._execute_dock_turn = fake_turn  # type: ignore[assignment]
    task = asyncio.create_task(dock._bg_watcher_loop())
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
    except TimeoutError:
        stop_event.set()
    await asyncio.wait_for(task, timeout=2.0)
    assert task.done(), "watcher loop did not stop"


async def test_idle_session_wakes_on_a_done_notice(tmp_path: Path, monkeypatch) -> None:
    import quartz.tui.render as render_mod
    from quartz.tui.render import BlockPrinter

    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=80, color_system=None)
    monkeypatch.setattr(render_mod, "printer", BlockPrinter(test_console))

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        rt = _runtime(kernel, tmp_path)
        assert (await kernel.exec_cell("bg = spawn('echo alive')")).ok

        dock = _dock(rt)
        notifications: list[tuple[str, str]] = []
        dock._notify = lambda title, body="": notifications.append((title, body))  # type: ignore[assignment]
        turns: list[str] = []
        await _run_watcher(dock, turns)

        assert turns == ["turn"], "a done event did not wake the session"
        assert rt.messages, "the notice never reached the conversation"
        assert "[bash-done" in rt.messages[-1]["content"]
        assert "command: echo alive" in rt.messages[-1]["content"]
        chat = buf.getvalue()
        assert "[bash-done" not in chat
        assert "echo alive" not in chat
        assert "command:" not in chat
        assert len(notifications) == 1
        _title, body = notifications[0]
        assert body.startswith("[bash-done pid:")
        assert "echo alive" not in body
        assert "command:" not in body
        assert "\n" not in body
    finally:
        kernel.close()


async def test_a_running_turn_is_not_interrupted_by_a_done_notice(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        rt = _runtime(kernel, tmp_path)
        assert (await kernel.exec_cell("bg = spawn('echo alive')")).ok
        # Let the done event actually arrive before checking the busy path.
        import time

        deadline = time.monotonic() + 6.0
        while not kernel.has_pending_events() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert kernel.has_pending_events()

        dock = _dock(rt)
        dock._turn_running = True
        turns: list[str] = []
        await _run_watcher(dock, turns, seconds=0.4)
        # Busy session: the event stays queued for the turn to pick up itself.
        assert turns == []
        assert kernel.has_pending_events()
    finally:
        kernel.close()


async def test_bg_watcher_loop_zero_poll_when_idle(tmp_path: Path) -> None:
    from quartz.kernel.base import BaseKernel

    class _CountingKernel(BaseKernel):
        def __init__(self, cwd: Path) -> None:
            super().__init__(cwd)
            self.wait_calls = 0

        def start(self, timeout: float = 10.0) -> None:
            pass

        def close(self) -> None:
            self.wake_event_waiters(result=False)

        async def wait_event(self, timeout: float | None = None) -> bool:
            self.wait_calls += 1
            return await super().wait_event(timeout=timeout)

    kernel = _CountingKernel(tmp_path)
    rt = _runtime(kernel, tmp_path)  # type: ignore[arg-type]
    dock = _dock(rt)
    refresh_calls = 0

    def _refresh() -> None:
        nonlocal refresh_calls
        refresh_calls += 1

    dock._refresh_bg_count = _refresh  # type: ignore[assignment]
    task = asyncio.create_task(dock._bg_watcher_loop())
    await asyncio.sleep(0.05)
    refresh_calls = 0
    kernel.wait_calls = 0
    await asyncio.sleep(0.6)
    assert refresh_calls == 0
    assert kernel.wait_calls == 0
    assert dock._stop_event is not None
    dock._stop_event.set()
    await asyncio.wait_for(task, timeout=1.0)


# --- from test_inline_images.py ---
PNG = ImageAttachment("image/png", "QUJD" * 2000, "a.png")
JPG = ImageAttachment("image/jpeg", "QUJD", "a.jpg")


def test_detect_protocols() -> None:
    assert detect_image_protocol({"QUARTZ_IMAGE_PROTOCOL": "kitty"}, isatty=False) == "kitty"
    assert detect_image_protocol({"KITTY_WINDOW_ID": "1"}, isatty=True) == "kitty"
    assert detect_image_protocol({"TERM": "xterm-ghostty"}, isatty=True) == "kitty"
    assert detect_image_protocol({"TERM_PROGRAM": "iTerm.app"}, isatty=True) == "iterm2"
    assert detect_image_protocol({"TERM_PROGRAM": "WezTerm"}, isatty=True) == "iterm2"


def test_detect_none_for_pipes_tmux_unknown() -> None:
    assert detect_image_protocol({"KITTY_WINDOW_ID": "1"}, isatty=False) == "none"
    assert detect_image_protocol({"KITTY_WINDOW_ID": "1", "TMUX": "x"}, isatty=True) == "none"
    assert detect_image_protocol({"TERM": "xterm-256color"}, isatty=True) == "none"
    assert detect_image_protocol({"QUARTZ_IMAGE_PROTOCOL": "none", "KITTY_WINDOW_ID": "1"}, isatty=True) == "none"


def test_kitty_chunking() -> None:
    seq = kitty_sequence("A" * 10000, 30)
    parts = seq.split("\x1b\\")[:-1]
    assert len(parts) == 3
    assert parts[0].startswith("\x1b_Ga=T,f=100,c=30,q=2,m=1;")
    assert parts[1].startswith("\x1b_Gm=1;")
    assert parts[2].startswith("\x1b_Gm=0;")


def test_iterm2_sequence() -> None:
    seq = iterm2_sequence("QUJD", 20, "x.png")
    assert seq.startswith("\x1b]1337;File=inline=1;") and seq.endswith(":QUJD\x07")
    assert "width=20" in seq


def test_format_support_and_fallback() -> None:
    assert image_sequence(PNG, "kitty", 20) is not None
    assert image_sequence(JPG, "kitty", 20) is None  # kitty needs PNG
    assert image_sequence(JPG, "iterm2", 20) is not None
    assert image_sequence(PNG, "none", 20) is None
    assert preview_renderable(JPG, protocol="kitty") is None


def test_renderable_emits_raw_sequence_on_terminal_only() -> None:
    seq = "\x1b_Gtest\x1b\\"
    term = io.StringIO()
    Console(file=term, force_terminal=True, width=80).print(InlineImage(seq))
    assert seq in term.getvalue()
    plain = io.StringIO()
    Console(file=plain, force_terminal=False, width=80).print(InlineImage(seq))
    assert seq not in plain.getvalue()


def test_corrupt_inline_image_mention_does_not_crash_cli_or_dock(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    import quartz.cli.app as cli_app
    from quartz.tui.native_dock import NativeDock

    (tmp_path / "bad.png").write_bytes(b"not-a-png")
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=100, color_system=None)
    monkeypatch.setattr(cli_app, "console", test_console)

    rt = SimpleNamespace(cwd=tmp_path, messages=[], pending_images=[])
    cli_app._run_headless(rt, "check @bad.png", [])  # type: ignore[arg-type]
    assert "Error:" in buf.getvalue()
    assert rt.messages == []

    # Dock idle submission catches the same error cleanly without spawning a turn.
    printed: list[object] = []
    fake_dock = SimpleNamespace(
        rt=SimpleNamespace(cwd=tmp_path, messages=[], pending_images=[]),
        terminal_width=100,
        _invalidate=lambda: None,
        _execute_dock_turn=lambda: (_ for _ in ()).throw(AssertionError("should not run turn")),
    )
    monkeypatch.setattr(
        "quartz.tui.native_dock._active_printer",
        lambda: SimpleNamespace(block=printed.append),
    )
    __import__("asyncio").run(NativeDock._handle_submitted_idle(fake_dock, "check @bad.png"))  # type: ignore[arg-type]
    assert any("Error:" in str(item) for item in printed)


# --- from test_banner.py ---


def _make_state(
    *,
    model: str = "gpt-5.4",
    effort: str | None = "high",
    cwd: str | Path | None = None,
    prompt_tokens: int = 12_400,
    cached_tokens: int = 6_200,
    max_context_tokens: int = 128_000,
    total_cost_usd: float = 0.0,
    bg_count: int = 0,
    branch: str | None = "",
) -> BannerState:
    usage = TurnUsage(prompt_tokens=prompt_tokens, cached_tokens=cached_tokens, total_cost_usd=total_cost_usd)
    return BannerState(
        model=model,
        effort=effort,
        cwd=cwd if cwd is not None else Path.home() / "workspace" / "quartz",
        usage=usage,
        max_context_tokens=max_context_tokens,
        bg_count=bg_count,
        branch=branch,
    )


def test_wide_one_line_layout():
    state = _make_state(bg_count=0)
    lines = format_banner_plain(state, width=140)

    assert len(lines) == 1
    line = lines[0]
    assert "quartz v" not in line
    assert line.startswith("~/workspace/quartz")
    assert line.rstrip().endswith("gpt-5.4 · high")
    assert "ctx " not in line
    assert "CH " not in line
    assert "$" not in line
    assert "bg " not in line
    assert len(line) <= 140


def test_left_right_alignment():
    line = format_banner_plain(_make_state(branch="main"), width=140)[0]
    # cwd + branch flush left, model flush right, blank gap between.
    assert line.startswith("~/workspace/quartz · main")
    assert line.rstrip().endswith("gpt-5.4 · high")
    assert "  " in line


def test_branch_shown_after_cwd():
    line = format_banner_plain(_make_state(branch="feature/x"), width=140)[0]
    assert line.startswith("~/workspace/quartz · feature/x")


def test_narrow_stays_one_line():
    # Narrow terminals keep a single line: the cwd head gives way first.
    state = _make_state(bg_count=2)
    lines = format_banner_plain(state, width=55)

    assert len(lines) == 1
    assert lines[0].startswith("~/workspace/quartz")
    assert lines[0].rstrip().endswith("· bg x2 · /jobs")
    assert len(lines[0]) <= 55


def test_narrow_without_bg_stays_one_line():
    lines = format_banner_plain(_make_state(bg_count=0), width=70)

    assert len(lines) == 1
    assert lines[0].startswith("~/workspace/quartz")
    assert lines[0].rstrip().endswith("gpt-5.4 · high")


def test_effort_absent_omits_separator():
    for effort in (None, ""):
        state = _make_state(effort=effort)
        lines = format_banner_plain(state, width=140)
        assert len(lines) == 1
        assert lines[0].rstrip().endswith("gpt-5.4")
        assert "()" not in lines[0]


def test_effort_not_duplicated_when_model_name_ends_with_effort():
    state = _make_state(model="gemini-3.8-flash-high", effort="high")
    lines = format_banner_plain(state, width=140)
    assert len(lines) == 1
    assert lines[0].rstrip().endswith("gemini-3.8-flash-high")
    assert "· high" not in lines[0].rstrip().removesuffix("gemini-3.8-flash-high")

    state_diff = _make_state(model="gemini-3.8-flash-high", effort="medium")
    lines_diff = format_banner_plain(state_diff, width=140)
    assert lines_diff[0].rstrip().endswith("gemini-3.8-flash-high · medium")


def test_banner_hides_total_cost():
    state = _make_state(total_cost_usd=0.0424, bg_count=2)
    lines = format_banner_plain(state, width=140)
    assert len(lines) == 1
    assert "$" not in lines[0]
    assert "CH " not in lines[0]
    assert lines[0].rstrip().endswith("· bg x2 · /jobs")


def test_bg_count_shown_when_positive_on_both_layouts():
    state = _make_state(bg_count=3)

    wide = format_banner_plain(state, width=140)
    assert len(wide) == 1
    assert wide[0].rstrip().endswith("· bg x3 · /jobs")

    narrow = format_banner_plain(state, width=55)
    assert len(narrow) == 1
    assert narrow[0].rstrip().endswith("· bg x3 · /jobs")


def test_home_path_collapse():
    home = Path.home()

    at_home = format_banner_plain(_make_state(cwd=home), width=140)[0]
    assert at_home.startswith("~")
    assert " · ~" not in at_home.split("gpt-5.4")[0].removeprefix("~")

    under_home = format_banner_plain(_make_state(cwd=home / "projects" / "app"), width=140)[0]
    assert under_home.startswith("~/projects/app")

    outside_home = format_banner_plain(_make_state(cwd="/tmp/quartz-demo"), width=140)[0]
    assert outside_home.startswith("/tmp/quartz-demo")


def test_branch_dropped_before_cwd_on_narrow():
    # Width 30 cannot fit cwd + branch + model: the branch goes, the
    # model end stays intact.
    state = _make_state(branch="main", bg_count=2)
    line = format_banner_plain(state, width=30)[0]
    assert len(line) <= 30
    assert "main" not in line
    assert line.rstrip().endswith("· bg x2")


def test_branch_with_control_chars_is_hidden():
    line = format_banner_plain(_make_state(branch="evil\x1b[31m"), width=140)[0]
    assert line.startswith("~/workspace/quartz")
    assert "[" not in line.split("gpt-5.4")[0].removeprefix("~/workspace/quartz").strip(" ·")


def test_zero_tokens_and_zero_max_context():
    state = _make_state(prompt_tokens=0, cached_tokens=0, max_context_tokens=0)
    lines = format_banner_plain(state, width=140)

    assert len(lines) == 1
    assert "ctx " not in lines[0]
    assert "CH " not in lines[0]


def test_extreme_narrow_widths_truncate_gracefully():
    long_cwd = Path.home() / "workspace" / "very" / "deeply" / "nested" / "repository"
    state = _make_state(cwd=long_cwd, bg_count=2)

    for width in (40, 25, 10, 1, 0):
        expected_max = max(1, width)
        lines = format_banner_plain(state, width=width)
        assert len(lines) == 1
        for line in lines:
            assert len(line) <= expected_max

    lines_40 = format_banner_plain(state, width=40)
    assert "…" in lines_40[0]

    # Without bg jobs the banner is still a single (truncated) line.
    plain_lines = format_banner_plain(_make_state(cwd=long_cwd, bg_count=0), width=40)
    assert len(plain_lines) == 1
    assert "…" in plain_lines[0]


def test_formatted_text_matches_plain():
    state = _make_state(bg_count=1)
    for width in (140, 70, 30):
        text = format_banner_text(state, width=width)
        plain_lines = format_banner_plain(state, width=width)
        assert text.plain == "\n".join(plain_lines)


def test_fmt_k_m_format():
    assert _fmt_k(0) == "0"
    assert _fmt_k(500) == "500"
    assert _fmt_k(999) == "999"
    assert _fmt_k(1000) == "1.0k"
    assert _fmt_k(12_400) == "12.4k"
    assert _fmt_k(128_000) == "128.0k"
    assert _fmt_k(999_999) == "1000.0k"
    assert _fmt_k(1_000_000) == "1.0M"
    assert _fmt_k(1_048_576) == "1.0M"
    assert _fmt_k(1_500_000) == "1.5M"
    assert _fmt_k(2_000_000) == "2.0M"


def test_banner_m_format_context_window():
    # The 1M window formatting itself is covered by test_fmt_k_m_format;
    # the banner no longer renders usage metrics at any window size.
    state = _make_state(prompt_tokens=100_000, cached_tokens=50_000, max_context_tokens=1_000_000)
    line = format_banner_plain(state, width=140)[0]
    assert "ctx " not in line
    assert "1.0M" not in line

    state_half = _make_state(prompt_tokens=750_000, cached_tokens=0, max_context_tokens=1_500_000)
    line_half = format_banner_plain(state_half, width=140)[0]
    assert "ctx " not in line_half


def test_bg_count_only_even_when_bg_jobs_present():
    state = BannerState(
        model="gpt-5.4",
        effort="high",
        cwd=Path.home() / "workspace" / "quartz",
        usage=TurnUsage(prompt_tokens=12_400, cached_tokens=6_200),
        max_context_tokens=128_000,
        bg_count=4,
        bg_jobs=("Run pytest 2m", "git log 5s", "Run sleep 1m"),
        branch="",
    )
    lines = format_banner_plain(state, width=140)
    assert len(lines) == 1
    assert lines[0].rstrip().endswith("· bg x4 · /jobs")
    assert "Run pytest" not in lines[0]
    assert "git log" not in lines[0]

    narrow = format_banner_plain(state, width=55)
    assert len(narrow) == 1
    assert "bg x4" in narrow[0]
    assert "Run pytest" not in " ".join(narrow)


def test_banner_overflow_not_shown():
    # Overflow warnings moved to /usage; the banner stays identity-only.
    state = _make_state(prompt_tokens=71_300, cached_tokens=50_000, max_context_tokens=64_000)
    line = format_banner_plain(state, width=140)[0]
    assert "overflow" not in line
    assert "ctx " not in line


def test_git_branch_reads_head(tmp_path: Path) -> None:
    git = tmp_path / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    assert _git_branch(nested) == "main"


def test_git_branch_detached_and_missing(tmp_path: Path) -> None:
    assert _git_branch(tmp_path) is None
    git = tmp_path / ".git"
    git.mkdir()
    (git / "HEAD").write_text("0123456789abcdef0123456789abcdef01234567\n", encoding="utf-8")
    assert _git_branch(tmp_path) is None


def test_git_branch_unborn_branch_still_named(tmp_path: Path) -> None:
    git = tmp_path / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/heads/trunk\n", encoding="utf-8")
    assert _git_branch(tmp_path) == "trunk"


def test_git_branch_worktree_pointer(tmp_path: Path) -> None:
    real = tmp_path / "main-wt"
    (real / "worktrees" / "wt1").mkdir(parents=True)
    (real / "worktrees" / "wt1" / "HEAD").write_text("ref: refs/heads/wt1\n", encoding="utf-8")
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").write_text(f"gitdir: {real / 'worktrees' / 'wt1'}\n", encoding="utf-8")
    assert _git_branch(linked) == "wt1"
