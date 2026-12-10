"""The Textual dock: layout, status wake, inline images, banner.

Merged from `test_textual_dock.py`, `test_dock_status_wake.py`, `test_inline_images.py`, `test_banner.py`.
"""

from __future__ import annotations

import asyncio
import io
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console, Group
from rich.text import Text
from textual.app import App
from textual.widgets import OptionList, TextArea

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
from quartz.tui.textual_dock import TextualDock
from quartz.tui.textual_modals import OptionPicker
from quartz.tui.textual_output import ScrollbackOutput
from quartz.tui.textual_widgets import BannerPane, DividerPane, ProgressPane, _renderable_key

# --- from test_textual_dock.py ---

def _make_runtime(tmp_path: Path, *, plain_output: bool = False) -> _CLIRuntime:
    kernel = SimpleNamespace(
        interrupt=lambda: None,
        running_bash_count=lambda: 0,
        has_pending_events=lambda: False,
        wait_event=lambda timeout=0.25: False,
        wait_until_event=lambda stop, timeout=0.25: False,
        drain_events=list,
        dirty=False,
    )
    session = SimpleNamespace(
        id="test-session-123",
        save_messages=lambda *a, **k: None,
        save_usage=lambda *a, **k: None,
        save_kernel=lambda *a, **k: None,
        save_ui_meta=lambda *a, **k: None,
        cell_meta={},
        steering_indices=set(),
    )
    return _CLIRuntime(
        cwd=tmp_path,
        kernel=kernel,  # type: ignore[arg-type]
        client=object(),  # type: ignore[arg-type]
        provider_name="openai",
        model="gpt-5",
        effort="high",
        system_prompt="sys",
        active_session=session,  # type: ignore[arg-type]
        messages=[],
        usage_stats=TurnUsage(prompt_tokens=12_000, cached_tokens=6_000),
        max_context_tokens=100_000,
        compact_reserve_tokens=8_000,
        keep_recent_tokens=2_000,
        verbose=False,
        plain_output=plain_output,
        headless=False,
        notifications=False,
    )


def _dock_test_dock_status_wake(tmp_path: Path, **kwargs: object) -> TextualDock:
    return TextualDock(
        _make_runtime(tmp_path),
        history_path=tmp_path / "history",
        **kwargs,  # type: ignore[arg-type]
    )


async def test_resumed_dock_replays_async_and_drains_buffered_submit(tmp_path: Path) -> None:
    """Resumed mount paints history via the replay worker, not inside on_mount.

    A submit typed while replay is still painting must buffer and run only
    after the restored history, never interleaved into it.
    """
    dock = _dock_test_dock_status_wake(tmp_path, resumed=True)
    messages: list[dict[str, Any]] = []
    for i in range(150):  # 600 messages: many slices; mount must not block on them
        messages.append({"role": "user", "content": f"earlier question {i}"})
        messages.append({"role": "assistant", "content": f"earlier answer {i} " + "word " * 40})
        messages.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": f"tc{i}", "function": {"name": "ipython", "arguments": '{"code": "print(1)"}'}}],
        })
        messages.append({"role": "tool", "tool_call_id": f"tc{i}", "content": "1"})
    dock.rt.messages = messages
    dock.rt.cell_history = []

    handled: list[str] = []

    async def _fake_idle(text: str) -> None:
        handled.append(text)

    dock._handle_submitted_idle = _fake_idle  # type: ignore[method-assign]
    async with dock.run_test(size=(100, 30)) as pilot:
        # No settle pause yet: mount returned with replay still painting in
        # its worker (a blocking on_mount would have finished it already
        # only if replay were synchronous; either way _replaying gates the
        # submit below until the drain flips it off).
        assert dock._replaying is True
        dock.input.insert("follow up please")
        # Direct submit_input (the Enter path) buffers instead of dispatching.
        dock.submit_input()
        assert dock._replay_buffer == ["follow up please"]
        assert handled == []
        # Let replay finish; the buffered submit drains through the idle path.
        for _ in range(200):
            await pilot.pause()
            if not dock._replaying and handled:
                break
        assert dock._replaying is False
        assert handled == ["follow up please"]
        assert dock._replay_buffer == []
        dock.exit()


async def test_dock_mounts_and_renders_dock_rows(tmp_path: Path) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert dock.focused is dock.input
        assert not dock.input.placeholder
        assert 3 <= dock._get_inline_height() <= 4
        banner = str(dock.banner_pane.render())
        assert "quartz v" not in banner
        assert "gpt-5 · high" in banner
        divider = str(dock.divider_pane.render())
        assert "/help for commands" not in divider
        # Empty panes collapse instead of reserving a row.
        assert dock.progress_pane.display is False
        assert dock.completions_pane.display is False
        dock.exit()


async def test_dock_composer_sits_between_two_dividers(tmp_path: Path) -> None:
    # Exactly two rules: DividerPane above the composer and a plain
    # DividerPane below it, with the banner under the second. The screen's
    # own tall top/bottom borders (Screen:ansi:inline, specificity 0,2,1)
    # are both overridden, or a third line frames the dock.
    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert [child.id for child in dock.screen.children] == [
            "progress",
            "divider",
            "input-row",
            "completions",
            "divider-lower",
            "banner",
        ]
        divider = dock.divider_pane.region
        input_row = dock.query_one("#input-row").region
        lower = dock.query_one("#divider-lower").region
        banner = dock.banner_pane.region
        assert divider.y < input_row.y < lower.y < banner.y
        lower_text = str(dock.query_one("#divider-lower").render())
        assert "─" in lower_text and "queued" not in lower_text and "abort" not in lower_text
        for edge in ("border_top", "border_bottom"):
            matching = [
                rule
                for rule in dock.stylesheet.rules
                if "DockScreen:ansi:inline" in repr(rule.selector_set) and "(0, 2, 1)" in repr(rule.selector_set)
            ]
            assert matching, "DockScreen:ansi:inline border override missing"
            assert getattr(matching[0].styles, edge)[0] == ""
        dock.exit()
async def test_enter_submits_and_records_history(tmp_path: Path) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press(*"hello")
        await pilot.press("enter")
        await pilot.pause()
        assert dock.input.text == ""
        assert (tmp_path / "history").read_text().count("+hello") == 1
        assert any("hello" in chunk for chunk in dock._pending_output)
        dock.exit()


async def test_completion_popup_and_enter_applies(tmp_path: Path) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press(*"/he")
        await pilot.pause()
        values = [c.value for c in dock._completions.items]
        assert "/help" in values
        assert dock.completions_pane.display is True
        await pilot.press("tab")
        await pilot.pause()
        assert dock._completions.index == 0
        await pilot.press("enter")
        await pilot.pause()
        assert dock.input.text == dock._completions.items[0].value if dock._completions.items else True
        assert dock.completions_pane.display is False
        dock.exit()


async def test_backslash_enter_inserts_newline(tmp_path: Path) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press(*"lineone")
        await pilot.press("backslash")
        await pilot.press("enter")
        await pilot.pause()
        assert dock.input.text == "lineone\n"
        assert not dock._pending_output
        dock.exit()


async def test_ctrl_c_clears_draft_then_exits(tmp_path: Path) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press(*"draft")
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert dock.input.text == ""
        assert dock.is_running
        dock.exit()


async def test_history_up_and_down_restore_draft(tmp_path: Path) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    FileHistory(tmp_path / "history").append("older entry")
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press(*"draft")
        await pilot.press("up")
        await pilot.pause()
        assert dock.input.text == "older entry"
        await pilot.press("down")
        await pilot.pause()
        assert dock.input.text == "draft"
        dock.exit()


def test_print_above_sequence_writes_text_above_region(tmp_path: Path) -> None:
    writes: list[str] = []

    class FakeDriver:
        is_inline = True

        def write(self, data: str) -> None:
            writes.append(data)

        def flush(self) -> None:
            pass

    dock = _dock_test_dock_status_wake(tmp_path)
    dock._driver = FakeDriver()  # type: ignore[assignment]
    dock._previous_cursor_position = (0, 2)
    dock._queue_output("scrollback line\n")
    dock._flush_pending_above()
    sequence = writes[0]
    assert sequence.startswith("\r\x1b[2A\x1b[J")
    assert "scrollback line\n" in sequence
    assert dock._pending_output == []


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


def test_completion_complete_waits_for_inflight_prewarm(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("")
    engine = CompletionEngine(tmp_path, {})
    engine.prewarm()
    # No cache yet, but a warm is in flight: complete() waits for it instead
    # of starting a second scan, and still returns the right answer.
    assert [c.value for c in engine.complete("look at @app")] == ["@src/app.py"]


def test_renderable_key_distinguishes_style_only_changes() -> None:
    dim = Text("hello", style="dim")
    red = Text("hello", style="red")
    assert dim == red  # Rich Text equality ignores base style; the key must not
    assert _renderable_key(dim) != _renderable_key(red)
    assert _renderable_key(dim) == _renderable_key(Text("hello", style="dim"))
    assert _renderable_key(Group(dim)) == _renderable_key(Group(Text("hello", style="dim")))
    assert _renderable_key(Group(dim)) != _renderable_key(Group(red))
    assert _renderable_key("x") != _renderable_key(Text("x"))


def test_panes_skip_update_when_content_unchanged() -> None:
    # Count Static.update calls without mounting a widget: swap in a recorder.
    for pane, show in (
        (DividerPane(), lambda p: p.show(Text("─" * 10, style="dim"))),
        (ProgressPane(), lambda p: p.show(Text("Thinking...", style="dim"))),
    ):
        calls: list[Any] = []
        pane.update = lambda renderable="", _calls=calls, **kw: _calls.append(renderable)  # type: ignore[method-assign]
        show(pane)
        show(pane)
        show(pane)
        assert len(calls) == 1
        # A style-only change still repaints.
        if isinstance(pane, DividerPane):
            pane.show(Text("─" * 10, style="red"))
        else:
            pane.show(Text("Thinking...", style="red"))
        assert len(calls) == 2


def test_banner_pane_skips_refresh_when_banner_unchanged() -> None:
    pane = BannerPane(lambda: Text("banner follows branch", style="dim"))
    calls: list[Any] = []
    pane.update = lambda renderable="", **kw: calls.append(renderable)  # type: ignore[method-assign]
    pane.refresh_banner()
    pane.refresh_banner()
    assert len(calls) == 1



def test_banner_hides_usage_metrics(tmp_path: Path) -> None:
    # ctx / CH / cost live in /usage now; the pinned banner shows identity only.
    dock = _dock_test_dock_status_wake(tmp_path)
    text = dock._banner_text()
    assert "ctx " not in text.plain
    assert "CH " not in text.plain
    assert "$" not in text.plain


def test_unknown_theme_falls_back(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from quartz.tui.textual_support import DEFAULT_THEME, theme_name
    monkeypatch.setenv("QUARTZ_THEME", "not-a-theme")
    assert theme_name() == DEFAULT_THEME
    monkeypatch.setenv("QUARTZ_THEME", "ansi-light")
    assert theme_name() == "ansi-light"


async def test_ask_pushes_a_screen_and_returns_the_choice(tmp_path: Path) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        results: dict[str, str | None] = {}

        async def worker() -> None:
            results["value"] = await dock.ask(
                OptionPicker("Pick", [("alpha", "Alpha"), ("beta", "Beta")], "beta")
            )

        dock.run_worker(worker)
        for _ in range(100):
            await pilot.pause()
            if isinstance(dock.screen, OptionPicker):
                break
        assert isinstance(dock.screen, OptionPicker)
        assert dock.screen.query_one(OptionList).highlighted == 1
        await pilot.press("enter")
        for _ in range(100):
            await pilot.pause()
            if "value" in results:
                break
        assert results["value"] == "beta"


async def test_turn_work_runs_in_a_textual_worker(tmp_path: Path) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test():
        done = asyncio.Event()

        async def work() -> None:
            done.set()

        dock._launch_worker(work)
        await asyncio.wait_for(done.wait(), 2)
        assert any(worker.group == "turn" for worker in dock.workers)


async def test_immediate_work_skips_the_turn_lock(tmp_path: Path) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test():
        lock = dock._get_worker_lock()
        await lock.acquire()
        done = asyncio.Event()

        async def work() -> None:
            done.set()

        try:
            dock._launch_immediate(work)
            await asyncio.wait_for(done.wait(), 2)
        finally:
            lock.release()
        assert any(worker.group == "command" for worker in dock.workers)


def test_textual_private_hooks_still_exist() -> None:
    """The scrollback bridge and input filter depend on these Textual internals."""
    assert hasattr(App, "_print")
    assert hasattr(App, "_display")
    assert hasattr(App, "INLINE_PADDING")
    assert hasattr(App(), "_previous_cursor_position")
    keys = {
        getattr(binding, "key", binding[0] if isinstance(binding, tuple) else "")
        for binding in TextArea.BINDINGS
    }
    assert {"up", "down", "ctrl+c,super+c", "delete,ctrl+d"} <= keys


def test_dock_pins_the_app_size_to_the_tty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    seen: dict[str, Any] = {}

    def fake_run(self: Any, **kwargs: Any) -> None:
        seen.update(kwargs)

    monkeypatch.setattr("textual.app.App.run", fake_run)
    monkeypatch.setattr("quartz.tui.textual_dock.terminal_size", lambda: (91, 41))
    TextualDock.run(dock)
    assert seen["inline"] is True
    assert seen["size"] == (91, 41)


def test_dock_run_auto_names_before_printing_saved_footer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    dock.rt.messages.append({"role": "user", "content": "fix picker"})
    printed: list[str] = []

    def fake_auto_name(rt: Any) -> str:
        rt.active_session.name = "Fix Picker Nav"
        return "Fix Picker Nav"

    monkeypatch.setattr("textual.app.App.run", lambda self, **kw: None)
    monkeypatch.setattr("quartz.tui.textual_dock.terminal_size", lambda: (91, 41))
    monkeypatch.setattr("quartz.core.session_naming.auto_name_session_sync", fake_auto_name)
    monkeypatch.setattr("quartz.tui.render.console.print", lambda msg: printed.append(str(msg)))

    TextualDock.run(dock)
    assert dock.rt.active_session.name == "Fix Picker Nav"
    assert any('quartz -r "Fix Picker Nav"' in line for line in printed)


def test_dock_run_skips_auto_name_on_sigterm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    dock.rt.messages.append({"role": "user", "content": "fix picker"})
    called = False

    def fake_auto_name(rt: Any) -> None:
        nonlocal called
        called = True

    def raise_sigterm(self: Any, **kw: Any) -> None:
        raise SystemExit(0)

    monkeypatch.setattr("textual.app.App.run", raise_sigterm)
    monkeypatch.setattr("quartz.tui.textual_dock.terminal_size", lambda: (91, 41))
    monkeypatch.setattr("quartz.core.session_naming.auto_name_session_sync", fake_auto_name)
    monkeypatch.setattr("quartz.tui.render.console.print", lambda msg: None)

    with pytest.raises(SystemExit):
        TextualDock.run(dock)
    assert called is False


async def test_ctrl_shift_p_opens_the_command_palette(tmp_path: Path) -> None:
    from textual.command import CommandPalette

    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.press("ctrl+shift+p")
        await pilot.pause()
        assert isinstance(dock.screen, CommandPalette)


async def test_ctrl_p_stays_history_in_the_input(tmp_path: Path) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert dock.focused is dock.input


async def test_run_command_text_dispatches_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    calls: list[str] = []

    async def fake(text: str) -> None:
        calls.append(text)

    monkeypatch.setattr(dock, "_run_slash_command_async", fake)
    async with dock.run_test(size=(100, 30)) as pilot:
        dock.run_command_text("/theme")
        await pilot.pause()
    assert calls == ["/theme"]


async def test_run_command_text_ignores_input_while_a_modal_is_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dock = _dock_test_dock_status_wake(tmp_path)
    calls: list[str] = []

    async def fake(text: str) -> None:
        calls.append(text)

    monkeypatch.setattr(dock, "_run_slash_command_async", fake)
    async with dock.run_test(size=(100, 30)) as pilot:
        dock.push_screen(OptionPicker("Pick", [("a", "A")]))
        await pilot.pause()
        dock.run_command_text("/theme")
        await pilot.pause()
    assert calls == []


async def test_the_dock_publishes_its_palette_when_the_theme_changes(tmp_path: Path) -> None:
    from textual.theme import BUILTIN_THEMES

    from quartz.tui.palette import active_palette, palette_for

    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        dock.apply_theme("nord")
        await pilot.pause()
        assert active_palette() == palette_for(BUILTIN_THEMES["nord"])


async def test_the_dock_keeps_the_terminal_background_for_any_theme(tmp_path: Path) -> None:
    """The scrollback is terminal-owned; a theme must not paint a canvas under it."""
    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        dock.apply_theme("textual-dark")
        await pilot.pause()
        # `ansi=-1` is Textual's default colour: the terminal decides the background.
        assert dock.screen.styles.background.ansi == -1


# --- from test_dock_status_wake.py ---

def _dock(rt: AgentRuntime) -> TextualDock:
    """A dock with only the state the watcher loop touches, no Textual app."""
    dock = TextualDock.__new__(TextualDock)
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


async def _run_watcher(dock: TextualDock, turns: list[str], *, seconds: float = 1.0) -> None:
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


async def test_idle_session_wakes_on_a_done_notice(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        rt = _runtime(kernel, tmp_path)
        assert (await kernel.exec_cell("bg = bash('echo alive')")).ok

        dock = _dock(rt)
        turns: list[str] = []
        await _run_watcher(dock, turns)

        assert turns == ["turn"], "a done event did not wake the session"
        assert rt.messages, "the notice never reached the conversation"
        assert "[bash-done" in rt.messages[-1]["content"]
    finally:
        kernel.close()


async def test_a_running_turn_is_not_interrupted_by_a_done_notice(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        rt = _runtime(kernel, tmp_path)
        assert (await kernel.exec_cell("bg = bash('echo alive')")).ok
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
    assert parts[0].startswith("\x1b_Ga=T,f=100,c=30,m=1;")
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


def test_corrupt_inline_image_mention_does_not_crash_cli_or_dock(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace

    import quartz.cli.app as cli_app
    from quartz.tui.textual_dock import TextualDock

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
        "quartz.tui.textual_dock._active_printer",
        lambda: SimpleNamespace(block=printed.append),
    )
    __import__("asyncio").run(TextualDock._handle_submitted_idle(fake_dock, "check @bad.png"))  # type: ignore[arg-type]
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
    assert lines[0].rstrip().endswith("· bg x2")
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
    assert lines[0].rstrip().endswith("· bg x2")


def test_bg_count_shown_when_positive_on_both_layouts():
    state = _make_state(bg_count=3)

    wide = format_banner_plain(state, width=140)
    assert len(wide) == 1
    assert wide[0].rstrip().endswith("· bg x3")

    narrow = format_banner_plain(state, width=55)
    assert len(narrow) == 1
    assert narrow[0].rstrip().endswith("· bg x3")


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
    assert lines[0].rstrip().endswith("· bg x4")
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


# --- resize: the dock must never strand copies of itself ---


class _RecordingDriver:
    is_inline = True

    def __init__(self) -> None:
        self.written: list[str] = []

    def write(self, text: str) -> None:
        self.written.append(text)

    def flush(self) -> None:
        pass


def _dock_like() -> ScrollbackOutput:
    dock = ScrollbackOutput()
    dock._pending_output = []  # type: ignore[attr-defined]
    dock._pending_lock = threading.Lock()  # type: ignore[attr-defined]
    dock._app_thread = None  # type: ignore[attr-defined]
    return dock


class _Screen:
    def __init__(self, width: int, height: int) -> None:
        self.outer_size = SimpleNamespace(width=width, height=height)


def test_frame_wider_than_the_terminal_is_not_painted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A frame painted wider than the pty wraps into rows nothing ever erases."""
    dock = _dock_like()
    dock._driver = _RecordingDriver()  # type: ignore[attr-defined]
    monkeypatch.setattr("quartz.tui.textual_output.terminal_size", lambda *a, **k: (44, 34))

    assert dock._frame_matches_terminal(_Screen(44, 6)) is True
    assert dock._frame_matches_terminal(_Screen(100, 5)) is False


def test_frame_width_is_unchecked_without_an_inline_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    dock = _dock_like()
    dock._driver = SimpleNamespace(is_inline=False)  # type: ignore[attr-defined]
    monkeypatch.setattr("quartz.tui.textual_output.terminal_size", lambda *a, **k: (44, 34))

    assert dock._frame_matches_terminal(_Screen(100, 5)) is True


def test_rebuild_scrollback_clears_and_rerenders_at_new_width() -> None:
    """Width changes clear the viewport/scrollback and re-render buffered blocks at the new width."""
    from rich.text import Text
    from textual.geometry import Offset

    dock = _dock_like()
    driver = _RecordingDriver()
    dock._driver = driver  # type: ignore[attr-defined]
    dock._painted_width = 100
    dock._previous_cursor_position = Offset(2, 1)
    dock.is_running = False  # type: ignore[attr-defined]
    dock.refresh = lambda: None  # type: ignore[attr-defined]

    dock.emit_renderable(Text("alpha beta gamma delta epsilon zeta eta theta iota kappa"))
    dock._print("raw line")
    assert dock._pending_output  # queued before resize

    rebuilt = dock.rebuild_scrollback_for_width(30)

    assert rebuilt is True
    assert len(driver.written) == 1
    written = driver.written[0]
    assert written.startswith("\x1b[3J\x1b[2J\x1b[H")
    assert "alpha beta" in written
    assert "kappa" in written
    assert "raw line" in written
    # Re-rendered at 30 columns so the long sentence wrapped across multiple lines.
    body_lines = written.removeprefix("\x1b[3J\x1b[2J\x1b[H").splitlines()
    assert len(body_lines) >= 3
    assert dock._previous_cursor_position == Offset(0, 0)
    assert dock._painted_width == 30
    assert dock._pending_output == []

    # Calling again at the same width is a no-op.
    assert dock.rebuild_scrollback_for_width(30) is False
    assert len(driver.written) == 1


def test_rebuild_scrollback_is_a_no_op_when_the_width_is_unchanged() -> None:
    dock = _dock_like()
    driver = _RecordingDriver()
    dock._driver = driver  # type: ignore[attr-defined]
    dock._painted_width = 100

    assert dock.rebuild_scrollback_for_width(100) is False
    assert driver.written == []


def test_rebuild_scrollback_needs_a_previous_frame() -> None:
    dock = _dock_like()
    driver = _RecordingDriver()
    dock._driver = driver  # type: ignore[attr-defined]

    assert dock.rebuild_scrollback_for_width(44) is False
    assert driver.written == []


async def test_progress_pane_does_not_clip_todo_list_at_ten_rows(tmp_path: Path) -> None:
    from rich.console import Group
    from rich.text import Text

    dock = _dock_test_dock_status_wake(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        lines = [Text(f"summary {i}") for i in range(7)] + [
            Text("0/4 steps"),
            Text("  ● step 1"),
            Text("  ○ step 2"),
            Text("  ○ step 3"),
            Text("  ○ step 4"),
        ]
        dock.set_live_renderable(Group(*lines))
        await pilot.pause()
        assert dock.progress_pane.display is True
        assert dock.progress_pane.size.height == 12
        dock.exit()
