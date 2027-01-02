"""Unit tests for the zero-Textual native inline TUI (`QUARTZ_TUI=native`)."""

from __future__ import annotations

import asyncio
import io
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.text import Text

from quartz.tui.native_dock import NativeDock
from quartz.tui.native_editor import TextBuffer
from quartz.tui.native_keys import KeyDecoder, KeyEvent, PasteEvent
from quartz.tui.native_modals import (
    FormField,
    NativeOptionPicker,
    NativeSearchablePicker,
    NativeTextPrompt,
    NativeThemePicker,
)
from quartz.tui.native_pickers import (
    NativeCommandPalette,
    NativeFormPrompt,
    NativeModelPicker,
)
from quartz.tui.native_renderer import InlineRenderer
from quartz.tui.native_screens import NativeActivityScreen, NativeMcpScreen, NativeSettingsScreen
from quartz.tui.palette import active_palette, set_active_palette

# --- KeyDecoder ----------------------------------------------------------


def test_key_decoder_basic_and_ctrl_keys() -> None:
    dec = KeyDecoder()
    assert dec.feed(b"a") == [KeyEvent("a", text="a")]
    assert dec.feed(b"\r") == [KeyEvent("enter")]
    assert dec.feed(b"\n") == [KeyEvent("ctrl+j")]
    assert dec.feed(b"\x03") == [KeyEvent("ctrl+c")]
    assert dec.feed(b"\x04") == [KeyEvent("ctrl+d")]
    assert dec.feed(b"\x7f") == [KeyEvent("backspace")]
    assert dec.feed(b"\t") == [KeyEvent("tab")]


def test_key_decoder_csi_ss3_kitty_and_paste() -> None:
    dec = KeyDecoder()
    assert dec.feed(b"\x1b[A\x1b[B\x1b[C\x1b[D") == [
        KeyEvent("up"),
        KeyEvent("down"),
        KeyEvent("right"),
        KeyEvent("left"),
    ]
    assert dec.feed(b"\x1b[Z") == [KeyEvent("shift+tab")]
    assert dec.feed(b"\x1b[5~\x1b[6~\x1b[3~") == [
        KeyEvent("pageup"),
        KeyEvent("pagedown"),
        KeyEvent("delete"),
    ]
    assert dec.feed(b"\x1b[1;5D\x1b[1;5C") == [KeyEvent("ctrl+left"), KeyEvent("ctrl+right")]
    assert dec.feed(b"\x1b[13;2u") == [KeyEvent("shift+enter")]
    assert dec.feed(b"\x1b[112;6u") == [KeyEvent("ctrl+shift+p")]
    assert dec.feed(b"\x1b[27;2;13~") == [KeyEvent("shift+enter")]
    assert dec.feed(b"\x1bOA\x1bOH\x1bOF") == [KeyEvent("up"), KeyEvent("home"), KeyEvent("end")]
    assert dec.feed(b"\x1b[200~hello\r\nworld\x1b[201~") == [PasteEvent("hello\nworld")]


def test_key_decoder_utf8_and_escape_timeout() -> None:
    dec = KeyDecoder()
    raw = "日本語".encode()
    # Split across chunks
    assert dec.feed(raw[:2]) == []
    assert dec.feed(raw[2:]) == [
        KeyEvent("日", text="日"),
        KeyEvent("本", text="本"),
        KeyEvent("語", text="語"),
    ]
    assert dec.feed(b"\x1b") == []
    assert dec.has_pending_escape
    assert dec.flush_escape() == [KeyEvent("escape")]
    assert not dec.has_pending_escape


# --- TextBuffer ----------------------------------------------------------


def test_text_buffer_multiline_edit_and_soft_wrap() -> None:
    buf = TextBuffer()
    buf.insert("hello world")
    assert buf.text == "hello world"
    assert buf.cursor_location == (0, 11)

    buf.delete_word_backward()
    assert buf.text == "hello "
    buf.insert("quartz\nsecond line")
    assert buf.document.line_count == 2
    assert buf.cursor_location == (1, 11)

    buf.move_up()
    assert buf.cursor_location == (0, 11)
    buf.replace("!", (0, 12), (0, 12))
    assert buf.document.get_line(0) == "hello quartz!"

    rendered = buf.render(width=6, max_height=8)
    assert len(rendered.lines) >= 3
    assert 0 <= rendered.cursor[0] < len(rendered.lines)
    assert 0 <= rendered.cursor[1] < 6


def test_text_buffer_single_line_password_and_scroll() -> None:
    buf = TextBuffer("supersecretkey123", multiline=False, password=True)
    rendered = buf.render(width=8)
    assert len(rendered.lines) == 1
    assert set(rendered.lines[0].plain) == {"•"}
    assert len(rendered.lines[0].plain) <= 8


# --- InlineRenderer ------------------------------------------------------


def test_inline_renderer_paint_scrollback_resize_and_clear() -> None:
    stream = io.StringIO()
    renderer = InlineRenderer(stream)

    renderer.paint(["line1", "line2"], (1, 2), width=40)
    assert renderer.painted_height == 2
    assert "line1" in stream.getvalue()
    assert "line2" in stream.getvalue()

    # Queue scrollback above the dock
    renderer.queue_renderable(Text("agent reply"), width=40)
    renderer.paint(["line1", "line2"], (1, 2), width=40)
    out = stream.getvalue()
    assert "agent reply" in out

    # Resize rebuilds scrollback cleanly
    assert renderer.rebuild_scrollback(60)
    assert "\x1b[3J\x1b[2J\x1b[H" in stream.getvalue()

    renderer.clear_region()
    assert renderer.painted_height == 0


# --- NativeModals & NativeScreens ---------------------------------------


def _fake_rt(tmp_path: Path) -> Any:
    return SimpleNamespace(
        cwd=tmp_path,
        model="gpt-5",
        effort="medium",
        usage_stats=SimpleNamespace(prompt_tokens=0, completion_tokens=0, total_tokens=0, cost_usd=0.0),
        max_context_tokens=128000,
        messages=[],
        pending_images=[],
        plain_output=False,
        notifications=False,
        verbose=False,
        headless=False,
        active_session=SimpleNamespace(id="sess-1", name=None),
        kernel=SimpleNamespace(
            running_bash_jobs=list,
            bash_tail=lambda pid, lines=200: (True, ""),
            kill_bash=lambda pid: (True, "killed"),
            has_pending_events=lambda: False,
        ),
    )


def test_native_modals_behavior_and_rendering() -> None:
    picker = NativeOptionPicker("Pick", [("a", "Alpha", "on"), ("b", "Beta", "off")], current="a")
    lines, cursor = picker.render(60)
    assert cursor is None
    assert any("Alpha" in line for line in lines)
    picker.handle_event(KeyEvent("down"))
    picker.handle_event(KeyEvent("enter"))
    assert picker._done and picker._result == "b"

    sp = NativeSearchablePicker("Find", [("m1", "claude-sonnet"), ("m2", "gpt-5")], allow_custom=True)
    sp.handle_event(KeyEvent("g", text="g"))
    sp.handle_event(KeyEvent("p", text="p"))
    sp.handle_event(KeyEvent("enter"))
    assert sp._done and sp._result == "m2"

    tp = NativeTextPrompt("API Key", secret=True, default="abc")
    tp.handle_event(KeyEvent("d", text="d"))
    tp.handle_event(KeyEvent("enter"))
    assert tp._done and tp._result == "abcd"

    fp = NativeFormPrompt("Custom", [FormField("url", "URL"), FormField("key", "Key", required=False)])
    fp.handle_event(KeyEvent("enter"))  # advances to field 2
    fp.handle_event(KeyEvent("enter"))  # fails required check on url
    assert not fp._done
    fp.handle_event(KeyEvent("h", text="h"))
    fp.handle_event(KeyEvent("down"))
    fp.handle_event(KeyEvent("enter"))
    assert fp._done and fp._result == {"url": "h", "key": ""}

    mp = NativeModelPicker(
        "Model",
        ["gpt-5", "o3"],
        efforts_for=lambda _m: ["low", "medium", "high"],
        default_effort_for=lambda _m: "medium",
    )
    mp.handle_event(KeyEvent("right"))
    mp.handle_event(KeyEvent("enter"))
    assert mp._done and mp._result == ("gpt-5", "high")

    pal_before = active_palette()
    try:
        theme_picker = NativeThemePicker("quartz-ansi")
        theme_picker.handle_event(KeyEvent("down"))
        theme_picker.handle_event(KeyEvent("escape"))
        assert theme_picker._done and theme_picker._result is None
    finally:
        set_active_palette(pal_before)

    cmd_pal = NativeCommandPalette()
    cmd_lines, cmd_cursor = cmd_pal.render(60)
    assert cmd_cursor is not None
    assert any("Commands" in line for line in cmd_lines)
    cmd_pal.handle_event(KeyEvent("escape"))
    assert cmd_pal._done and cmd_pal._result is None


def test_native_screens_render_and_dismiss(tmp_path: Path) -> None:
    rt = _fake_rt(tmp_path)
    for screen in (NativeSettingsScreen(rt), NativeActivityScreen(rt), NativeMcpScreen(rt)):
        lines, _cursor = screen.render(80)
        assert len(lines) >= 3
        screen.handle_event(KeyEvent("escape"))
        assert screen._done


# --- NativeDock & CLI selection -----------------------------------------


@pytest.mark.asyncio
async def test_native_dock_ask_modal_and_dispatch(tmp_path: Path) -> None:
    rt = _fake_rt(tmp_path)
    stream = io.StringIO()
    dock = NativeDock(rt, history_path=tmp_path / "hist", stream=stream, size_fn=lambda: (80, 24))
    dock._loop = asyncio.get_running_loop()

    lines, cursor = dock.render_frame()
    assert cursor is not None
    assert any("❯" in line for line in lines)

    # Type into composer
    dock.dispatch_event(KeyEvent("h", text="h"))
    dock.dispatch_event(KeyEvent("i", text="i"))
    assert dock.input.text == "hi"
    rendered_lines, _ = dock.render_frame()
    prompt_line = next(line for line in rendered_lines if "❯" in line)
    assert "\x1b[0mhi" in prompt_line

    # Push modal, drive with keys, verify result
    picker = NativeOptionPicker("Choose", [("x", "X"), ("y", "Y")])
    task = asyncio.create_task(dock.ask(picker))
    await asyncio.sleep(0)
    assert dock.modal_open
    dock.dispatch_event(KeyEvent("down"))
    dock.dispatch_event(KeyEvent("enter"))
    assert await task == "y"
    assert not dock.modal_open


@pytest.mark.asyncio
async def test_native_dock_history_cycling_through_slash_commands(tmp_path: Path) -> None:
    rt = _fake_rt(tmp_path)
    dock = NativeDock(rt, history_path=tmp_path / "hist", stream=io.StringIO(), size_fn=lambda: (80, 24))
    dock._loop = asyncio.get_running_loop()

    for entry in ("hello world", "/usage", "/help", "follow up"):
        dock._history.append(entry)

    # Start with a draft and walk all the way up through slash commands without getting stuck.
    dock.dispatch_event(KeyEvent("d", text="d"))
    assert dock.input.text == "d"

    for expected in ("follow up", "/help", "/usage", "hello world"):
        dock.dispatch_event(KeyEvent("up"))
        assert dock.input.text == expected
        assert not dock.completions_visible()

    # Pressing Up again at the oldest entry must not open completions or trap Down.
    dock.dispatch_event(KeyEvent("up"))
    assert dock.input.text == "hello world"
    assert not dock.completions_visible()

    # Walk back down even if cursor is moved left from end-of-line.
    dock.dispatch_event(KeyEvent("left"))
    for expected in ("/usage", "/help", "follow up", "d"):
        dock.dispatch_event(KeyEvent("down"))
        assert dock.input.text == expected
        assert not dock.completions_visible()

    # Ctrl+C clear draft resets history cursor so the next Up starts from newest entry.
    dock.dispatch_event(KeyEvent("up"))
    assert dock.input.text == "follow up"
    dock.dispatch_event(KeyEvent("up"))
    assert dock.input.text == "/help"
    dock.dispatch_event(KeyEvent("ctrl+c"))
    assert dock.input.text == ""
    dock.dispatch_event(KeyEvent("up"))
    assert dock.input.text == "follow up"


@pytest.mark.asyncio
async def test_native_dock_slash_command_output_below_composer_and_esc_dismiss(tmp_path: Path) -> None:
    from quartz.core.pricing import TurnUsage
    from quartz.tui.render import set_active_dock

    rt = _fake_rt(tmp_path)
    rt.usage_stats = TurnUsage()
    stream = io.StringIO()
    dock = NativeDock(rt, history_path=tmp_path / "hist", stream=stream, size_fn=lambda: (80, 24))
    dock._loop = asyncio.get_running_loop()

    set_active_dock(dock)
    try:
        await dock._handle_submitted_idle("/usage")
        assert dock.has_command_output
        # Must NOT have been printed permanently to scrollback.
        assert not dock._renderer._pending_scrollback
        assert not dock._renderer._history

        lines, _cursor = dock.render_frame()
        plain = "\n".join(lines)
        prompt_idx = next(i for i, line in enumerate(lines) if "❯" in line)
        usage_idx = next(i for i, line in enumerate(lines) if "Last context:" in line)
        assert usage_idx > prompt_idx
        assert "Esc to dismiss" in plain

        # Esc dismisses the transient output panel cleanly.
        dock.dispatch_event(KeyEvent("escape"))
        assert not dock.has_command_output
        lines_after, _ = dock.render_frame()
        assert "Last context:" not in "\n".join(lines_after)

        # Long output is height-capped to terminal height, with a scroll hint
        # instead of a truncation notice (scrolling itself is covered below).
        dock.set_command_output(["\n".join(f"line {i}" for i in range(60))])
        capped_lines, _ = dock.render_frame()
        assert len(capped_lines) <= 24
        assert any("scroll" in line for line in capped_lines)
        assert any("/60" in line for line in capped_lines)

        # Submitting a normal chat prompt auto-clears transient command output.
        called = False

        async def _fake_turn() -> None:
            nonlocal called
            called = True

        dock._execute_dock_turn = _fake_turn  # type: ignore[method-assign]
        await dock._handle_submitted_idle("hello")
        assert called
        assert not dock.has_command_output
    finally:
        set_active_dock(None)


def test_format_command_output_lines_scroll_window_and_clamp() -> None:
    import re

    from quartz.tui.native_renderer import format_command_output_lines, render_command_output_window

    def strip_ansi(text: str) -> str:
        # Rich highlights bare numbers, splitting "line 99" with escape codes.
        return re.sub(r"\x1b\[[0-9;]*m", "", text)

    items = ["\n".join(f"line {i}" for i in range(100))]

    # Offset past the end clamps to the last full window.
    lines, window = render_command_output_window(items, 80, max_lines=11, scroll_offset=999)
    plain = strip_ansi("\n".join(lines))
    assert window.total_lines == 100
    assert window.content_budget == 10
    assert window.scroll_offset == 90
    assert window.max_offset == 90
    assert len(lines) == 11
    assert "line 99" in plain
    assert "line 0" not in plain
    assert "lines 91\u2013100/100" in plain

    # Negative offsets clamp to the top; the plain helper honours the offset.
    top = strip_ansi("\n".join(format_command_output_lines(items, 80, max_lines=11, scroll_offset=-5)))
    assert "line 0" in top
    assert "line 99" not in top

    # At narrow widths the wrapping footer is reserved from the budget, so
    # the pane still respects max_lines.
    narrow = format_command_output_lines(items, 30, max_lines=11)
    assert len(narrow) <= 11
    assert len(narrow) > 1

    # Short output keeps the plain dismiss footer and needs no scrolling.
    short = "\n".join(format_command_output_lines(["only line"], 80, max_lines=11))
    assert "only line" in short
    assert "Esc to dismiss" in short
    assert "scroll" not in short


@pytest.mark.asyncio
async def test_native_dock_command_output_pane_scrolls(tmp_path: Path) -> None:
    rt = _fake_rt(tmp_path)
    dock = NativeDock(rt, history_path=tmp_path / "hist", stream=io.StringIO(), size_fn=lambda: (80, 24))
    dock._loop = asyncio.get_running_loop()

    def plain_frame() -> str:
        import re

        frame_lines, _cursor = dock.render_frame()
        assert len(frame_lines) <= 24
        # Rich highlights bare numbers, splitting "line 99" with escape codes.
        return re.sub(r"\x1b\[[0-9;]*m", "", "\n".join(frame_lines))

    dock.set_command_output(["\n".join(f"line {i}" for i in range(60))])
    assert "line 0" in plain_frame()

    # PgDn works without a prior explicit render (scroll refreshes the window).
    dock.dispatch_event(KeyEvent("pagedown"))
    plain = plain_frame()
    assert "line 0" not in plain
    assert "line 59" not in plain
    assert "/60" in plain and "scroll" in plain

    # End jumps to the last window; extra Downs stay clamped (one Up then
    # leaves the bottom, proving the offset did not accumulate past it).
    dock.dispatch_event(KeyEvent("end"))
    assert "line 59" in plain_frame()
    for _ in range(3):
        dock.dispatch_event(KeyEvent("down"))
    assert "line 59" in plain_frame()
    dock.dispatch_event(KeyEvent("up"))
    assert "line 59" not in plain_frame()

    # Home returns to the top, and a single Down moves exactly one line.
    dock.dispatch_event(KeyEvent("home"))
    assert "line 0" in plain_frame()
    dock.dispatch_event(KeyEvent("down"))
    plain = plain_frame()
    assert "line 0" not in plain
    assert "line 1\n" in plain
    assert "lines 2\u2013" in plain

    # Ctrl+N / Ctrl+P are aliases, and scrolling preserves the composer draft.
    dock.dispatch_event(KeyEvent("d", text="d"))
    assert dock.input.text == "d"
    dock.dispatch_event(KeyEvent("ctrl+n"))
    assert "lines 3\u2013" in plain_frame()
    dock.dispatch_event(KeyEvent("ctrl+p"))
    assert "lines 2\u2013" in plain_frame()
    assert dock.input.text == "d"

    # Fresh output resets the pane to the top.
    dock.set_command_output(["\n".join(f"fresh {i}" for i in range(60))])
    plain = plain_frame()
    assert "fresh 0" in plain
    assert "fresh 59" not in plain

    # Esc still dismisses, and Up is history again once the pane is gone.
    dock.dispatch_event(KeyEvent("escape"))
    assert not dock.has_command_output
    assert "fresh 0" not in plain_frame()


def test_select_tui_accepts_native(monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.cli.app import _select_tui

    monkeypatch.setenv("QUARTZ_TUI", "native")
    monkeypatch.setattr(sys, "platform", "linux")
    assert _select_tui() == "native"

    monkeypatch.setattr(sys, "platform", "win32")
    assert _select_tui() == "native"

    monkeypatch.setenv("QUARTZ_TUI", "plain")
    assert _select_tui() == "plain"


def test_native_dock_imports_zero_textual_modules() -> None:
    """Importing NativeDock + modals + screens must never pull in textual."""
    code = (
        "import sys; "
        "import quartz.tui.native_dock, quartz.tui.native_modals, quartz.tui.native_screens, quartz.tui.modals; "
        "loaded = [m for m in sys.modules if m == 'textual' or m.startswith('textual.')]; "
        "assert not loaded, f'Unexpected textual imports: {loaded[:5]}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_key_decoder_double_esc_alt_utf8_and_empty_csi_params() -> None:
    from quartz.tui.native_keys import KeyDecoder, KeyEvent

    dec = KeyDecoder()
    # ESC immediately followed by arrow-up (\x1b[A) must yield escape + up, not literal "[A".
    assert dec.feed(b"\x1b\x1b[A") == [KeyEvent("escape"), KeyEvent("up")]

    # Alt + multi-byte UTF-8 must consume the whole character without leaking \ufffd.
    assert dec.feed(b"\x1b" + "é".encode()) == []
    assert dec.feed(b"a") == [KeyEvent("a", text="a")]

    # Empty leading CSI param preserves modifier position (ESC [ ; 5 A -> ctrl+up).
    assert dec.feed(b"\x1b[;5A") == [KeyEvent("ctrl+up")]


def test_native_dock_compose_frame_tracks_last_frame_and_rewraps_completions(tmp_path: Path) -> None:
    from quartz.tui.completion import CompletionEngine

    rt = _fake_rt(tmp_path)
    dock = NativeDock(rt, history_path=tmp_path / "hist", stream=io.StringIO(), size_fn=lambda: (100, 24))
    dock._engine = CompletionEngine(tmp_path, {"/help": "Show comprehensive interactive keyboard shortcuts and help"})
    for ch in "/he":
        dock.dispatch_event(KeyEvent(ch, text=ch))
    assert dock.completions_visible()

    wide_frame = dock.compose_frame(width=100, height=24)
    assert dock.last_frame is wide_frame
    assert wide_frame.total_rows == len(wide_frame.lines)
    assert wide_frame.editor_rows == 1
    assert any("interactive keyboard shortcuts" in line for line in wide_frame.lines)

    # Rendering at a narrower width derives fresh completion rows without needing a re-query.
    narrow_frame = dock.compose_frame(width=28, height=24)
    assert dock.last_frame is narrow_frame
    assert not any("interactive keyboard shortcuts" in line for line in narrow_frame.lines)

    # Command output window is captured on last_frame and cleared on dismissal.
    dock.set_command_output(["\n".join(f"row {i}" for i in range(40))])
    assert dock.last_frame is None
    out_frame = dock.compose_frame(width=80, height=20)
    assert out_frame.command_output_window is not None
    assert out_frame.command_output_window.total_lines == 40
    assert out_frame.total_rows <= 20
    dock.clear_command_output()
    assert dock.last_frame is None


@pytest.mark.asyncio
async def test_native_dock_debounces_rapid_typing_and_flushes_on_tab(tmp_path: Path) -> None:
    from quartz.tui.completion import CompletionEngine
    from quartz.tui.dock_completions import CompletionDebouncer

    rt = _fake_rt(tmp_path)
    dock = NativeDock(rt, history_path=tmp_path / "hist", stream=io.StringIO(), size_fn=lambda: (80, 24))
    dock._loop = asyncio.get_running_loop()
    dock._completion_debouncer = CompletionDebouncer(delay_s=0.05)

    engine = CompletionEngine(tmp_path, {"/help": "Show help", "/helpers": "List helpers"})
    queries: list[str] = []
    orig_complete = engine.complete

    def _spy_complete(text: str) -> list[Any]:
        queries.append(text)
        return orig_complete(text)

    engine.complete = _spy_complete  # type: ignore[method-assign]
    dock._engine = engine

    # Plain prose never triggers completion filtering at all.
    for ch in "hello":
        dock.dispatch_event(KeyEvent(ch, text=ch))
    assert queries == []
    dock.dispatch_event(KeyEvent("ctrl+c"))

    # Rapid typing of a slash command coalesces into a pending debounce timer.
    for ch in "/he":
        dock.dispatch_event(KeyEvent(ch, text=ch))
    assert queries == []
    assert dock._completion_debouncer.has_pending

    # Pressing Tab immediately flushes the pending query once and applies the completion.
    dock.dispatch_event(KeyEvent("tab"))
    assert queries == ["/he"]
    assert dock.input.text == "/help"
    assert not dock.completions_visible()
    assert not dock._completion_debouncer.has_pending


def test_key_decoder_skips_osc_dcs_apc_and_x10_mouse() -> None:
    from quartz.tui.native_keys import KeyDecoder, KeyEvent

    dec = KeyDecoder()
    # OSC terminated by BEL, DCS terminated by ST, APC terminated by ST, X10 mouse (3 bytes), then 'a'
    stream = b"\x1b]0;title\x07\x1bPpayload\x1b\\\x1b_Gdata\x1b\\\x1b[M !#a"
    events = dec.feed(stream)
    assert events == [KeyEvent("a", text="a")]

    # Split OSC across chunks
    assert dec.feed(b"\x1b]52;c;abc") == []
    assert dec.feed(b"\x1b\\b") == [KeyEvent("b", text="b")]


def test_key_decoder_discards_overlong_csi_and_ignores_release_and_surrogates() -> None:
    from quartz.tui.native_keys import KeyDecoder, KeyEvent

    dec = KeyDecoder()
    # Overlong CSI sequence (>32 bytes) followed by 'z'
    assert dec.feed(b"\x1b[" + b"1;" * 20 + b"Hz") == [KeyEvent("z", text="z")]
    # Kitty key-release (:3) ignored
    assert dec.feed(b"\x1b[97;1:3u") == []
    # UTF-16 surrogate rejected
    assert dec.feed(b"\x1b[55296;1u") == []
    # Valid press still works
    assert dec.feed(b"\x1b[97;1:1u") == [KeyEvent("a", text="a")]


def test_inline_renderer_clamps_height_and_skips_noop_park_cursor() -> None:
    import io

    from quartz.tui.native_renderer import InlineRenderer

    buf = io.StringIO()
    renderer = InlineRenderer(buf)
    lines = [f"row {i}" for i in range(10)]
    renderer.paint(lines, (8, 3), width=40, height=4)
    assert renderer.painted_height == 4
    assert renderer.cursor_row == 3
    buf.seek(0)
    buf.truncate(0)
    # Identical repaint + cursor position should emit zero bytes
    renderer.paint(lines, (8, 3), width=40, height=4)
    assert buf.getvalue() == ""


def test_modal_frame_preserves_wrapped_lines_and_cursor_row() -> None:
    from rich.text import Text

    from quartz.tui.native_modals import _modal_frame

    body = [Text("A" * 30), Text("target")]
    lines, cursor = _modal_frame("Title", body, "", width=20, cursor_in_body=(1, 2))
    # First body line wraps to 2 physical lines, pushing row 1 down by 1
    assert len(lines) >= 6
    assert cursor == (5, 4)


def test_text_buffer_tabs_and_zwj_emoji_wrap() -> None:
    from quartz.tui.native_editor import TextBuffer

    buf = TextBuffer("\tfoo", multiline=True)
    rendered = buf.render(20)
    assert rendered.lines[0].plain == "    foo"
    assert rendered.cursor == (0, 7)

    emoji = "👨‍👩‍👧‍👦"
    ebuf = TextBuffer(emoji + "x", multiline=True)
    erendered = ebuf.render(4)
    assert len(erendered.lines) == 1
    assert erendered.lines[0].plain == emoji + "x"


def test_markdown_streamer_nested_four_backtick_fence() -> None:
    from quartz.tui.render import MarkdownBlockStreamer

    blocks: list[str] = []
    streamer = MarkdownBlockStreamer(blocks.append)
    streamer.feed("````md\n```py\nprint(1)\n```\n\nstill inside\n````\n\nafter\n\n")
    streamer.flush()
    assert len(blocks) == 2
    assert "still inside" in blocks[0]
    assert blocks[1] == "after"


def test_completion_trigger_and_engine_across_newline_and_tab(tmp_path: Any) -> None:
    from quartz.tui.completion import CompletionEngine
    from quartz.tui.dock_completions import is_completion_trigger

    (tmp_path / "notes.md").write_text("hi", encoding="utf-8")
    eng = CompletionEngine(tmp_path, commands={})
    assert is_completion_trigger("hello\n@no") is True
    assert is_completion_trigger("hello\t@no") is True
    assert is_completion_trigger("@notes.md ") is False
    assert is_completion_trigger("/usage ") is True
    assert [c.value for c in eng.complete("hi\n@no")] == ["@notes.md"]
    assert eng.complete("@notes.md ") == []


def test_mcp_screen_handles_bad_shlex_and_empty_command() -> None:
    from quartz.tui.native_screens import NativeMcpScreen

    screen = object.__new__(NativeMcpScreen)
    screen._add_transport_idx = 0
    screen._status = ""
    from quartz.tui.native_editor import TextBuffer

    screen._add_fields = [TextBuffer("srv"), TextBuffer('"unterminated'), TextBuffer("")]
    screen._save_new_server()
    assert "Invalid command" in screen._status

    screen._add_fields = [TextBuffer("srv"), TextBuffer("   "), TextBuffer("")]
    screen._save_new_server()
    assert "required" in screen._status.lower() or "empty" in screen._status.lower()


def test_run_standalone_async_returns_none_when_not_tty(monkeypatch: Any) -> None:
    import asyncio
    import sys

    from quartz.tui.native_modals import NativeOptionPicker, run_standalone_async

    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    result = asyncio.run(run_standalone_async(NativeOptionPicker("Pick", [("a", "A")])))
    assert result is None


def test_markdown_streamer_preview_tail_matches_preview_splitlines() -> None:
    from quartz.tui.render import MarkdownBlockStreamer

    blocks: list[str] = []
    streamer = MarkdownBlockStreamer(blocks.append)
    assert streamer.preview_tail(12) == []

    chunks = [
        "```python\n",
        "line1\nline2   \n\n",
        "line4\n",
        "partial",
        " tail  ",
        "\n   \n",
        "last\n",
        "```\n",
    ]
    for ch in chunks:
        streamer.feed(ch)
        assert streamer.preview_tail(3) == streamer.preview().splitlines()[-3:]
        assert streamer.preview_tail(12) == streamer.preview().splitlines()[-12:]
    assert streamer.preview_tail(0) == []


def test_turn_view_delta_invalidates_once_when_clearing_status() -> None:
    from types import SimpleNamespace

    from rich.console import Console

    from quartz.tui.render import MarkdownBlockStreamer, TurnProgressTracker
    from quartz.tui.turn_view import TuiTurnView

    snapshots: list[Any] = []
    printer = SimpleNamespace(markdown=lambda _b: None, after_print=None, reset=lambda: None)
    tracker = TurnProgressTracker(Console(width=80), printer, live_renderer=snapshots.append)  # type: ignore[arg-type]
    rt = SimpleNamespace(plain_output=False, verbose=False, cell_history=[], active_session=SimpleNamespace(todos=[]))
    view = TuiTurnView(rt, tracker, MarkdownBlockStreamer(printer.markdown))  # type: ignore[arg-type]

    view.on_status("Retrying...")
    before = len(snapshots)
    view.on_text_delta("hello world\n")
    assert len(snapshots) - before == 1
    assert tracker.active_status_label is None
    assert tracker.streaming_preview_lines == ("hello world",)
    assert tracker.streaming_preview == "hello world"

    view.on_status("Finalizing...")
    before_finish = len(snapshots)
    view.finish()
    # One invalidation in finish() clearing both preview lines and status label.
    assert len(snapshots) - before_finish == 1
    assert tracker.streaming_preview_lines == ()
    assert tracker.active_status_label is None


def test_text_buffer_delta_undo_coalescing_and_text_before_cursor() -> None:
    from quartz.tui.native_editor import TextBuffer

    buf = TextBuffer("alpha\nbeta\ngamma", multiline=True)
    buf.move_cursor((1, 2))
    assert buf.text_before_cursor() == "alpha\nbe"
    buf.move_cursor((0, 3))
    assert buf.text_before_cursor() == "alp"

    # Coalesces consecutive single-char inserts at the advancing cursor.
    buf.move_cursor((1, 4))
    for ch in "123":
        buf.insert(ch)
    assert buf.text == "alpha\nbeta123\ngamma"
    assert len(buf._undo_stack) == 1
    assert buf.undo() is True
    assert buf.text == "alpha\nbeta\ngamma"

    # Moving cursor breaks coalescing.
    buf.move_cursor((1, 0))
    buf.insert("X")
    buf.move_cursor((1, 2))
    buf.insert("Y")
    assert len(buf._undo_stack) == 2
    assert buf.undo() is True
    assert buf.text == "alpha\nXbeta\ngamma"
    assert buf.undo() is True
    assert buf.text == "alpha\nbeta\ngamma"

    # Multi-line insert, replace, line-join backspace, and clear undo cleanly.
    buf.move_cursor((1, 2))
    buf.insert("!\n?\n")
    assert buf.undo() is True
    assert buf.text == "alpha\nbeta\ngamma"

    buf.replace("BETA", (1, 0), (1, 4))
    assert buf.text == "alpha\nBETA\ngamma"
    assert buf.undo() is True
    assert buf.text == "alpha\nbeta\ngamma"

    buf.move_cursor((1, 0))
    assert buf.backspace() is True
    assert buf.text == "alphabeta\ngamma"
    assert buf.undo() is True
    assert buf.text == "alpha\nbeta\ngamma"

    buf.clear()
    assert buf.text == ""
    assert buf.undo() is True
    assert buf.text == "alpha\nbeta\ngamma"


def test_text_buffer_ascii_fast_path_and_render_plain() -> None:
    from quartz.tui.native_editor import TextBuffer, _display_width_slice, _wrap_line

    assert _wrap_line("abcdef", 2) == ((0, 2, "ab"), (2, 4, "cd"), (4, 6, "ef"))
    assert _display_width_slice("abcdef", 1, 5) == 4
    buf = TextBuffer("hello\nworld", multiline=True)
    buf.move_cursor((1, 5))
    plain_lines, cursor, is_ph = buf.render_plain(5, max_height=8)
    assert plain_lines == ["hello", "world"]
    assert cursor == (1, 4)
    assert is_ph is False


def test_key_decoder_cursor_handles_mixed_sequences() -> None:
    from quartz.tui.native_keys import KeyDecoder, KeyEvent, PasteEvent

    dec = KeyDecoder()
    # Feed split escape/UTF-8/paste boundaries with no data loss or stale cursor.
    stream = b"a\x1b]0;title\x07\x1b[A\xc3\xa9\x1b[200~hi\r\nthere\x1b[201~z\x1b"
    evts = dec.feed(stream[:1]) + dec.feed(stream[1:8]) + dec.feed(stream[8:15]) + dec.feed(stream[15:])
    assert dec.has_pending_escape is True
    evts.extend(dec.flush_escape())
    assert evts == [
        KeyEvent("a", text="a"),
        KeyEvent("up"),
        KeyEvent("é", text="é"),
        PasteEvent("hi\nthere"),
        KeyEvent("z", text="z"),
        KeyEvent("escape"),
    ]


def test_native_dock_caches_dims_and_coalesces_paints(tmp_path: Any) -> None:
    import asyncio
    import io
    from types import SimpleNamespace

    from quartz.tui.native_dock import NativeDock

    calls = 0

    def size_fn() -> tuple[int, int]:
        nonlocal calls
        calls += 1
        return (100, 30)

    rt = SimpleNamespace(
        model="gpt-5",
        effort=None,
        cwd=tmp_path,
        usage_stats=SimpleNamespace(prompt_tokens=0, completion_tokens=0, cache_hit_tokens=0, cost_usd=0.0),
        max_context_tokens=128000,
        pending_images=[],
        plain_output=False,
        notifications=False,
        active_session=None,
        messages=[],
    )
    dock = NativeDock(rt, history_path=tmp_path / "history", stream=io.StringIO(), size_fn=size_fn)

    async def _run() -> None:
        dock._loop = asyncio.get_running_loop()
        dock._app_thread = __import__("threading").get_ident()
        dock._refresh_terminal_dims()
        before = calls
        assert dock.terminal_width == 100
        assert dock.terminal_height == 30
        assert dock.terminal_width == 100
        assert calls == before

        dock._paint_now()
        assert calls == before

        paint_count = 0
        orig_paint = dock._paint_now

        def _counting_paint(*, force: bool = False) -> None:
            nonlocal paint_count
            paint_count += 1
            orig_paint(force=force)

        dock._paint_now = _counting_paint  # type: ignore[method-assign]
        dock._schedule_paint()
        dock._schedule_paint()
        dock._schedule_paint()
        await asyncio.sleep(0.02)
        assert paint_count == 1
        dock._loop = None

    asyncio.run(_run())


def test_turn_inspector_and_activity_detail_caching() -> None:
    from types import SimpleNamespace

    from quartz.tui.native_screens import NativeActivityScreen, NativeTurnInspectorModal

    cell = SimpleNamespace(ok=True, stdout="ok", stderr="", result=None)
    rt = SimpleNamespace(cell_history=[("print(1)", cell, 0.1)])
    modal = NativeTurnInspectorModal(rt)
    first = modal._build_lines(60)
    second = modal._build_lines(60)
    assert first is second
    wider = modal._build_lines(80)
    assert wider is not first

    # NativeActivityScreen fingerprint detects head changes and appends without full compare.
    screen = object.__new__(NativeActivityScreen)
    screen._detail_pid = 1
    screen._detail_job = {"pid": 1, "command": "echo hi", "status": "running", "elapsed_s": 1.0}
    screen._detail_output = "A" * 1000
    screen._scroll = 0
    screen._follow = False
    screen._status = ""
    screen._last_total_lines = 0
    screen._host = None
    screen._render_detail(80)
    cached_lines = screen._detail_lines_cache[1]
    screen._render_detail(80)
    assert screen._detail_lines_cache[1] is cached_lines
    screen._detail_output = "B" + "A" * 999
    screen._render_detail(80)
    assert screen._detail_lines_cache[1] is not cached_lines


def test_terminal_write_lock_serializes_osc_and_inline_renderer() -> None:
    import threading

    from quartz import herdr
    from quartz.tui.native_renderer import InlineRenderer

    in_write = False
    overlaps = 0
    guard = threading.Lock()

    class _CheckingStream:
        def write(self, data: str) -> int:
            nonlocal in_write, overlaps
            with guard:
                if in_write:
                    overlaps += 1
                in_write = True
            try:
                threading.Event().wait(0.0002)
            finally:
                with guard:
                    in_write = False
            return len(data)

        def flush(self) -> None:
            pass

    stream = _CheckingStream()
    renderer = InlineRenderer(stream)  # type: ignore[arg-type]

    def _paint_worker() -> None:
        for i in range(10):
            renderer.paint([f"row {i}"], (0, 0), width=40, force=True)

    def _osc_worker() -> None:
        for _ in range(10):
            herdr._write_osc("\x1b]7501;state=working\x1b\\", stream)  # type: ignore[arg-type]

    t1 = threading.Thread(target=_paint_worker)
    t2 = threading.Thread(target=_osc_worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert overlaps == 0
