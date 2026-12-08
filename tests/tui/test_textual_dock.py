"""Tests for the inline Textual dock: input, completions, history, modals, scrollback."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from textual.app import App
from textual.widgets import OptionList, TextArea

from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime as _CLIRuntime
from quartz.tui.completion import CompletionEngine
from quartz.tui.history import FileHistory
from quartz.tui.textual_dock import TextualDock
from quartz.tui.textual_modals import OptionPicker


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


def _dock(tmp_path: Path, **kwargs: object) -> TextualDock:
    return TextualDock(
        _make_runtime(tmp_path),
        history_path=tmp_path / "history",
        **kwargs,  # type: ignore[arg-type]
    )


async def test_dock_mounts_and_renders_dock_rows(tmp_path: Path) -> None:
    dock = _dock(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert dock.focused is dock.input
        assert 3 <= dock._get_inline_height() <= 4
        banner = str(dock.banner_pane.render())
        from quartz import __version__

        assert f"quartz v{__version__}" in banner
        assert "gpt-5 (high)" in banner
        divider = str(dock.divider_pane.render())
        assert "/help for commands" in divider
        # Empty panes collapse instead of reserving a row.
        assert dock.progress_pane.display is False
        assert dock.completions_pane.display is False
        dock.exit()


async def test_enter_submits_and_records_history(tmp_path: Path) -> None:
    dock = _dock(tmp_path)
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
    dock = _dock(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press(*"/he")
        await pilot.pause()
        values = [c.value for c in dock._completions]
        assert "/help" in values
        assert dock.completions_pane.display is True
        await pilot.press("tab")
        await pilot.pause()
        assert dock._completion_index == 0
        await pilot.press("enter")
        await pilot.pause()
        assert dock.input.text == dock._completions[0].value if dock._completions else True
        assert dock.completions_pane.display is False
        dock.exit()


async def test_backslash_enter_inserts_newline(tmp_path: Path) -> None:
    dock = _dock(tmp_path)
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
    dock = _dock(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press(*"draft")
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert dock.input.text == ""
        assert dock.is_running
        dock.exit()


async def test_history_up_and_down_restore_draft(tmp_path: Path) -> None:
    dock = _dock(tmp_path)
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

    dock = _dock(tmp_path)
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


def test_usage_bar_banner_reflects_context(tmp_path: Path) -> None:
    dock = _dock(tmp_path)
    text = dock._banner_text()
    assert "ctx 100.0k (12.0%)" in text.plain
    assert "CH 50.0%" in text.plain


def test_unknown_theme_falls_back(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from quartz.tui.textual_support import DEFAULT_THEME, theme_name

    monkeypatch.setenv("QUARTZ_THEME", "not-a-theme")
    assert theme_name() == DEFAULT_THEME
    monkeypatch.setenv("QUARTZ_THEME", "ansi-light")
    assert theme_name() == "ansi-light"


async def test_run_screen_uses_a_worker_and_push_screen_wait(tmp_path: Path) -> None:
    dock = _dock(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        task = asyncio.create_task(
            asyncio.to_thread(
                dock.pick_option,
                "Pick",
                [("alpha", "Alpha"), ("beta", "Beta")],
                "beta",
            )
        )
        for _ in range(100):
            await pilot.pause()
            if isinstance(dock.screen, OptionPicker):
                break
        assert isinstance(dock.screen, OptionPicker)
        assert dock.screen.query_one(OptionList).highlighted == 1
        await pilot.press("enter")
        assert await asyncio.wait_for(task, 5) == "beta"


async def test_run_screen_refuses_the_app_thread(tmp_path: Path) -> None:
    dock = _dock(tmp_path)
    async with dock.run_test():
        with pytest.raises(RuntimeError, match="app thread"):
            dock.run_screen(OptionPicker("Pick", [("a", "A")]))


async def test_turn_work_runs_in_a_textual_worker(tmp_path: Path) -> None:
    dock = _dock(tmp_path)
    async with dock.run_test():
        done = asyncio.Event()

        async def work() -> None:
            done.set()

        dock._launch_worker(work)
        await asyncio.wait_for(done.wait(), 2)
        assert any(worker.group == "turn" for worker in dock.workers)


async def test_immediate_work_skips_the_turn_lock(tmp_path: Path) -> None:
    dock = _dock(tmp_path)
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
    dock = _dock(tmp_path)
    seen: dict[str, Any] = {}

    def fake_run(self: Any, **kwargs: Any) -> None:
        seen.update(kwargs)

    monkeypatch.setattr("textual.app.App.run", fake_run)
    monkeypatch.setattr("quartz.tui.textual_dock.terminal_size", lambda: (91, 41))
    TextualDock.run(dock)
    assert seen["inline"] is True
    assert seen["size"] == (91, 41)


async def test_ctrl_shift_p_opens_the_command_palette(tmp_path: Path) -> None:
    from textual.command import CommandPalette

    dock = _dock(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.press("ctrl+shift+p")
        await pilot.pause()
        assert isinstance(dock.screen, CommandPalette)


async def test_ctrl_p_stays_history_in_the_input(tmp_path: Path) -> None:
    dock = _dock(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert dock.focused is dock.input


async def test_run_command_text_dispatches_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dock = _dock(tmp_path)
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
    dock = _dock(tmp_path)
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

    dock = _dock(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        dock.apply_theme("nord")
        await pilot.pause()
        assert active_palette() == palette_for(BUILTIN_THEMES["nord"])


async def test_the_dock_keeps_the_terminal_background_for_any_theme(tmp_path: Path) -> None:
    """The scrollback is terminal-owned; a theme must not paint a canvas under it."""
    dock = _dock(tmp_path)
    async with dock.run_test(size=(100, 30)) as pilot:
        dock.apply_theme("textual-dark")
        await pilot.pause()
        # `ansi=-1` is Textual's default colour: the terminal decides the background.
        assert dock.screen.styles.background.ansi == -1
