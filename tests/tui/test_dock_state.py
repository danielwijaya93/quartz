"""Dock popup/history state machines, tested without a Textual app."""

from __future__ import annotations

from pathlib import Path

from quartz.tui.completion import Completion
from quartz.tui.dock_completions import SUPPRESS_SECONDS, CompletionPopup
from quartz.tui.dock_history import HistoryNavigator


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
