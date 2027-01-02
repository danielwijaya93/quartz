"""Completion popup state for the dock, independent of Textual.

The widget owns the input buffer, the pane, and the engine; this owns the
popup's own state machine — which candidates are showing, which one is
selected, what prefix produced them, and when the popup must stay shut after
a selection so it does not immediately reopen.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from quartz.tui.completion import Completion

#: How long a completed insertion suppresses the popup, so it does not reopen
#: against the text it just wrote.
SUPPRESS_SECONDS = 0.2

#: Delay before running completion filtering during rapid typing.
#: Filtering and cache warming are non-blocking, so default to 0 ms.
DEBOUNCE_SECONDS = 0.0

__all__ = [
    "DEBOUNCE_SECONDS",
    "SUPPRESS_SECONDS",
    "CompletionDebouncer",
    "CompletionPopup",
    "is_completion_trigger",
]


def _current_at_token(text_before_cursor: str) -> str | None:
    """Return the ``@path`` token immediately left of the cursor, or None."""
    if not text_before_cursor or text_before_cursor[-1].isspace():
        return None
    idx = len(text_before_cursor) - 1
    while idx >= 0 and not text_before_cursor[idx].isspace():
        idx -= 1
    word = text_before_cursor[idx + 1 :]
    return word if word.startswith("@") else None


def is_completion_trigger(text_before_cursor: str) -> bool:
    """Fast check for whether *text_before_cursor* can trigger `/cmd`, `/cmd arg`, or `@file` completions."""
    if text_before_cursor.startswith("/"):
        if not any(ch.isspace() for ch in text_before_cursor):
            return True
        if " " in text_before_cursor:
            _cmd, rest = text_before_cursor.split(" ", 1)
            if not any(ch.isspace() for ch in rest) and not rest.startswith("@"):
                return True
    return _current_at_token(text_before_cursor) is not None


class CompletionDebouncer:
    """Coalesces rapid completion queries onto a single delayed evaluation.

    When no asyncio loop is active (or ``delay_s <= 0``), runs synchronously
    so unit tests and headless callers stay deterministic without sleeps.
    """

    def __init__(self, delay_s: float = DEBOUNCE_SECONDS) -> None:
        self.delay_s = max(0.0, float(delay_s))
        self._handle: Any | None = None
        self._pending: Callable[[], None] | None = None

    @property
    def has_pending(self) -> bool:
        return self._pending is not None

    def schedule(
        self,
        callback: Callable[[], None],
        *,
        loop: asyncio.AbstractEventLoop | None = None,
        immediate: bool = False,
    ) -> None:
        """Schedule *callback* after ``delay_s``, replacing any pending call."""
        self.cancel()
        if immediate or self.delay_s <= 0.0 or loop is None or loop.is_closed():
            callback()
            return
        self._pending = callback
        self._handle = loop.call_later(self.delay_s, self._fire)

    def flush(self) -> bool:
        """Run any pending debounced callback immediately. Returns True if one ran."""
        cb = self._pending
        self.cancel()
        if cb is None:
            return False
        cb()
        return True

    def cancel(self) -> None:
        """Cancel any pending debounced callback without running it."""
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        self._pending = None

    def _fire(self) -> None:
        cb = self._pending
        self._handle = None
        self._pending = None
        if cb is not None:
            cb()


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
