"""Input-history navigation for the dock, independent of Textual.

`FileHistory` owns the file; this owns the cursor into it — which entry is
showing, and the draft that is restored when the user walks back past the
oldest entry.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from quartz.tui.history import FileHistory

__all__ = ["HistoryNavigator"]


@dataclass
class HistoryNavigator:
    """A cursor over the on-disk input history."""

    path: Path
    history: FileHistory = field(init=False)
    index: int = -1
    draft: str = ""

    def __init__(self, path: Path, history: FileHistory | None = None) -> None:
        self.path = path
        self.history = history or FileHistory(path)
        self.index = -1
        self.draft = ""

    @property
    def active(self) -> bool:
        """Whether the cursor is in the history rather than on the draft."""
        return self.index >= 0

    def prev(self, current: str) -> str | None:
        """Text to show for one step back, or `None` when there is nothing to show."""
        entries = self.history.load()
        if not entries:
            return None
        if self.index < 0:
            self.draft = current
        next_index = min(self.index + 1, len(entries) - 1)
        if next_index == self.index:
            return None
        self.index = next_index
        return entries[next_index]

    def next(self) -> str | None:
        """Text to show for one step forward, or `None` when already on the draft."""
        if self.index < 0:
            return None
        entries = self.history.load()
        self.index -= 1
        return self.draft if self.index < 0 else entries[self.index]

    def reset(self) -> None:
        self.index = -1
        self.draft = ""

    def append(self, text: str) -> None:
        self.history.append(text)
        self.reset()
