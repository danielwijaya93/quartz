"""Completion popup state for the dock, independent of Textual.

The widget owns the input buffer, the pane, and the engine; this owns the
popup's own state machine — which candidates are showing, which one is
selected, what prefix produced them, and when the popup must stay shut after
a selection so it does not immediately reopen.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from quartz.tui.completion import Completion

#: How long a completed insertion suppresses the popup, so it does not reopen
#: against the text it just wrote.
SUPPRESS_SECONDS = 0.2

__all__ = ["SUPPRESS_SECONDS", "CompletionPopup"]


@dataclass
class CompletionPopup:
    """Which completions are showing and which is selected."""

    items: list[Completion] = field(default_factory=list)
    index: int | None = None
    prefix: str = ""
    suppress_until: float = 0.0

    @property
    def visible(self) -> bool:
        return bool(self.items)

    @property
    def selected(self) -> Completion | None:
        if self.index is None or not self.items:
            return None
        return self.items[self.index]

    @property
    def accepted(self) -> Completion | None:
        """The candidate Tab applies: the highlighted row, else the top row."""
        if self.selected is not None:
            return self.selected
        return self.items[0] if self.items else None

    def is_suppressed(self, now: float | None = None) -> bool:
        """Whether a selection still holds the popup shut."""
        return (now if now is not None else time.monotonic()) < self.suppress_until

    def update(self, prefix: str, items: list[Completion]) -> None:
        """Replace the candidates for *prefix*, keeping the selection only if it still applies."""
        if [c.value for c in items] != [c.value for c in self.items]:
            self.index = None
        self.prefix = prefix
        self.items = items

    def cycle(self, delta: int) -> None:
        """Move the selection by *delta*, wrapping around; opens onto an end when unselected."""
        if not self.items:
            return
        count = len(self.items)
        if self.index is None:
            self.index = 0 if delta > 0 else count - 1
        else:
            self.index = (self.index + delta) % count

    def close(self) -> None:
        self.items = []
        self.index = None

    def suppress(self, now: float | None = None) -> None:
        """Keep the popup shut briefly after an insertion."""
        self.suppress_until = (now if now is not None else time.monotonic()) + SUPPRESS_SECONDS
        self.close()
