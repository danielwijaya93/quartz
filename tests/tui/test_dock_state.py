"""Dock popup/history state machines, tested without a Textual app."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from rich.text import Text

from quartz.tui.completion import Completion, CompletionEngine
from quartz.tui.dock_completions import (
    SUPPRESS_SECONDS,
    CompletionDebouncer,
    CompletionPopup,
    is_completion_trigger,
)
from quartz.tui.dock_history import HistoryNavigator
from quartz.tui.native_editor import TextBuffer
from quartz.tui.native_renderer import (
    CommandOutputWindow,
    DockFrameState,
    InlineRenderer,
    compose_dock_frame,
    format_divider_text,
)


def _items(*values: str) -> list[Completion]:
    return [Completion(value=v, start=0, display=v) for v in values]


def test_popup_starts_closed() -> None:
    popup = CompletionPopup()
    assert popup.visible is False
    assert popup.selected is None
    assert popup.index is None


def test_popup_update_shows_candidates_and_clears_stale_selection() -> None:
    popup = CompletionPopup()
    popup.update("/", _items("a", "b"))
    assert popup.visible is True
    assert popup.prefix == "/"

    popup.cycle(1)
    assert popup.selected is not None and popup.selected.value == "a"

    # A different candidate set invalidates the selection; the same one keeps it.
    popup.update("/", _items("a", "b"))
    assert popup.index == 0
    popup.update("/x", _items("c", "d"))
    assert popup.index is None


def test_popup_cycle_wraps_and_opens_from_either_end() -> None:
    popup = CompletionPopup()
    popup.update("", _items("a", "b", "c"))

    popup.cycle(1)
    assert popup.index == 0
    popup.cycle(1)
    popup.cycle(1)
    popup.cycle(1)
    assert popup.index == 0

    fresh = CompletionPopup()
    fresh.update("", _items("a", "b", "c"))
    fresh.cycle(-1)
    assert fresh.index == 2


def test_popup_accepted_prefers_highlighted_row_else_top_row() -> None:
    popup = CompletionPopup()
    assert popup.accepted is None

    popup.update("", _items("a", "b"))
    assert popup.accepted is not None and popup.accepted.value == "a"

    popup.cycle(1)
    popup.cycle(1)
    assert popup.accepted is not None and popup.accepted.value == "b"

    popup.close()
    assert popup.accepted is None


def test_popup_cycle_with_no_items_is_a_noop() -> None:
    popup = CompletionPopup()
    popup.cycle(1)
    assert popup.index is None


def test_popup_suppression_closes_and_times_out() -> None:
    popup = CompletionPopup()
    popup.update("/", _items("a"))
    popup.suppress(now=100.0)

    assert popup.visible is False
    assert popup.is_suppressed(now=100.0 + SUPPRESS_SECONDS / 2) is True
    assert popup.is_suppressed(now=100.0 + SUPPRESS_SECONDS) is False


def test_history_navigator_walks_entries_and_restores_draft(tmp_path: Path) -> None:
    nav = HistoryNavigator(tmp_path / "history")
    nav.append("first")
    nav.append("second")

    assert nav.active is False
    assert nav.prev("draft") == "second"
    assert nav.active is True
    assert nav.prev("draft") == "first"
    # Already at the oldest entry: nothing new to show.
    assert nav.prev("draft") is None
    assert nav.next() == "second"
    assert nav.next() == "draft"
    assert nav.active is False
    # Past the draft: no further movement.
    assert nav.next() is None


def test_history_navigator_empty_history_returns_none(tmp_path: Path) -> None:
    nav = HistoryNavigator(tmp_path / "history")
    assert nav.prev("draft") is None
    assert nav.next() is None


def test_history_navigator_append_resets_the_cursor(tmp_path: Path) -> None:
    nav = HistoryNavigator(tmp_path / "history")
    nav.append("one")
    nav.prev("draft")
    assert nav.active is True
    nav.append("two")
    assert nav.active is False
    assert nav.draft == ""


def test_is_completion_trigger() -> None:
    assert is_completion_trigger("/") is True
    assert is_completion_trigger("/help") is True
    assert is_completion_trigger("/usage ") is True
    assert is_completion_trigger("/usage 7") is True
    assert is_completion_trigger("/help arg1 arg2") is False
    assert is_completion_trigger("@") is True
    assert is_completion_trigger("look at @src/a") is True
    assert is_completion_trigger("") is False
    assert is_completion_trigger("hello world") is False
    assert is_completion_trigger("user@example.com") is False


class _FakeHandle:
    def __init__(self, callback: Any) -> None:
        self.callback = callback
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


class _FakeLoop:
    def __init__(self) -> None:
        self.handles: list[tuple[float, _FakeHandle]] = []

    def is_closed(self) -> bool:
        return False

    def call_later(self, delay: float, callback: Any) -> _FakeHandle:
        handle = _FakeHandle(callback)
        self.handles.append((delay, handle))
        return handle

    def fire_active(self) -> int:
        fired = 0
        for _delay, handle in list(self.handles):
            if not handle.cancelled:
                handle.cancelled = True
                handle.callback()
                fired += 1
        return fired


def test_completion_debouncer_sync_coalesce_flush_and_cancel() -> None:
    calls: list[str] = []
    debouncer = CompletionDebouncer(delay_s=0.05)

    # Without an event loop, schedule executes synchronously for deterministic tests.
    debouncer.schedule(lambda: calls.append("sync"), loop=None)
    assert calls == ["sync"]
    assert not debouncer.has_pending

    # With a loop, rapid calls cancel earlier handles and coalesce into one run.
    loop = _FakeLoop()
    debouncer.schedule(lambda: calls.append("first"), loop=loop)  # type: ignore[arg-type]
    debouncer.schedule(lambda: calls.append("second"), loop=loop)  # type: ignore[arg-type]
    debouncer.schedule(lambda: calls.append("third"), loop=loop)  # type: ignore[arg-type]
    assert len(loop.handles) == 3
    assert loop.handles[0][1].cancelled is True
    assert loop.handles[1][1].cancelled is True
    assert loop.handles[2][1].cancelled is False
    assert debouncer.has_pending is True
    assert calls == ["sync"]

    assert loop.fire_active() == 1
    assert calls == ["sync", "third"]
    assert debouncer.has_pending is False

    # flush() runs the pending callback immediately and cancels its timer.
    debouncer.schedule(lambda: calls.append("flushed"), loop=loop)  # type: ignore[arg-type]
    assert debouncer.flush() is True
    assert calls == ["sync", "third", "flushed"]
    assert debouncer.flush() is False
    assert loop.fire_active() == 0

    # cancel() drops the pending callback without running it.
    debouncer.schedule(lambda: calls.append("cancelled"), loop=loop)  # type: ignore[arg-type]
    debouncer.cancel()
    assert not debouncer.has_pending
    assert loop.fire_active() == 0
    assert calls == ["sync", "third", "flushed"]


def test_completion_engine_skips_skills_for_non_slash_and_narrows_file_queries(
    tmp_path: Path, monkeypatch: Any
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "alpha.py").write_text("")
    (tmp_path / "src" / "alpine.py").write_text("")
    (tmp_path / "readme.md").write_text("")

    skill_calls = 0

    def _fake_skills(*, cwd: Path) -> dict[str, str]:
        nonlocal skill_calls
        skill_calls += 1
        return {"/my-skill": "Demo skill"}

    monkeypatch.setattr("quartz.core.prompt.skill_slash_commands", _fake_skills)

    engine = CompletionEngine(tmp_path)
    # Non-slash prose and @file queries must not trigger skill discovery.
    assert engine.complete("hello world") == []
    assert [c.value for c in engine.complete("see @alp")] == ["@src/alpha.py", "@src/alpine.py"]
    assert skill_calls == 0

    # Progressive narrowing reuses cached subset; exact repeat hits cache; backspace widens.
    assert [c.value for c in engine.complete("see @alph")] == ["@src/alpha.py"]
    assert engine._last_file_query is not None
    assert engine._last_file_query[1] == "alph"
    assert [c.value for c in engine.complete("other @alph")] == ["@src/alpha.py"]
    assert engine.complete("other @alph")[0].start == len("other ")
    # Basename-prefix matches (@src/alpha.py, @src/alpine.py) rank ahead of mid-basename (@readme.md).
    assert [c.value for c in engine.complete("see @a")] == [
        "@src/alpha.py",
        "@src/alpine.py",
        "@readme.md",
    ]

    # Slash queries load skills once and reuse the TTL cache.
    slash = engine.complete("/my")
    assert [c.value for c in slash] == ["/my-skill"]
    assert skill_calls == 1
    assert [c.value for c in engine.complete("/my-s")] == ["/my-skill"]
    assert skill_calls == 1


def test_command_output_window_scrolled_clamps_navigation_keys() -> None:
    win = CommandOutputWindow(total_lines=50, content_budget=10, scroll_offset=5)
    assert win.max_offset == 40
    assert win.scrolled("up") == 4
    assert win.scrolled("ctrl+p") == 4
    assert win.scrolled("down") == 6
    assert win.scrolled("ctrl+n") == 6
    assert win.scrolled("pageup") == 0
    assert win.scrolled("pagedown") == 15
    assert win.scrolled("home") == 0
    assert win.scrolled("end") == 40
    assert win.scrolled("enter") is None


def test_compose_dock_frame_derives_layout_and_formats_completions_at_width() -> None:
    editor = TextBuffer("hello\nworld", multiline=True)
    items = (
        Completion(
            value="/very-long-command-name",
            start=0,
            display="/very-long-command-name",
            meta="A very long description that must clip",
        ),
    )
    wide = compose_dock_frame(
        DockFrameState(
            width=80,
            max_height=24,
            progress=Text("working..."),
            divider_top=format_divider_text(width=80),
            editor=editor,
            banner=Text("banner"),
            completion_items=items,
            completion_selected=0,
        )
    )
    narrow = compose_dock_frame(
        DockFrameState(
            width=24,
            max_height=24,
            progress=Text("working..."),
            divider_top=format_divider_text(width=24),
            editor=editor,
            banner=Text("banner"),
            completion_items=items,
            completion_selected=0,
        )
    )
    assert wide.total_rows == len(wide.lines)
    assert wide.editor_top == 2  # progress + top divider
    assert wide.editor_rows == 2
    assert narrow.total_rows == len(narrow.lines)
    assert any("A very long description" in line for line in wide.lines)
    assert not any("A very long description" in line for line in narrow.lines)


def test_inline_renderer_separates_painted_rows_from_viewport_height() -> None:
    import io

    stream = io.StringIO()
    renderer = InlineRenderer(stream)
    renderer.paint(["row 1", "row 2"], (1, 0), width=60, height=30)
    assert renderer.painted_height == 2
    assert renderer.painted_width == 60
    assert renderer.viewport_height == 30

    renderer.clear_region()
    assert renderer.painted_height == 0
    assert renderer.viewport_height == 30


def test_slash_command_completion_includes_usage_hints_and_arg_completions(tmp_path: Path) -> None:
    engine = CompletionEngine(tmp_path)

    usage_hits = engine.complete("/us")
    assert len(usage_hits) == 1
    assert usage_hits[0].value == "/usage"
    assert "[7d | 30d | <N>d | all]" in usage_hits[0].display

    usage_args = engine.complete("/usage ")
    assert [c.value for c in usage_args] == ["7d", "30d", "all"]
    assert all(c.start == len("/usage ") for c in usage_args)

    assert [c.value for c in engine.complete("/usage 7")] == ["7d"]
    assert [c.value for c in engine.complete("/trace er")] == ["errors"]
    assert "list" in [c.value for c in engine.complete("/mcp ")]


def test_command_palette_shows_usage_and_returns_canonical_name(tmp_path: Path) -> None:
    from quartz.tui.native_keys import KeyEvent
    from quartz.tui.native_pickers import NativeCommandPalette

    palette = NativeCommandPalette(cwd=tmp_path)
    palette._filter = TextBuffer("/usage", multiline=False)
    palette._refilter()

    assert palette._matches
    name, _desc = palette._matches[0]
    assert name == "/usage"
    rendered, _ = palette.render(100)
    assert any("[7d | 30d | <N>d | all]" in line for line in rendered)

    palette.handle_event(KeyEvent("enter"))
    assert palette._result == "/usage"


def test_format_help_separates_long_usage_from_description() -> None:
    from quartz.core.commands import COMMAND_REGISTRY

    help_text = COMMAND_REGISTRY.format_help()
    assert "/usage [7d | 30d | <N>d | all]  Show" in help_text
    assert "/trace [N | errors | slow [ms] | all]  Inspect" in help_text
