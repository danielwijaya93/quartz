"""Shared helpers for the quartz test suite."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any

import pytest

from quartz.core.compact import CompactionResult
from quartz.core.events import TurnObserver
from quartz.kernel.client import CellResult


@pytest.fixture(scope="session", autouse=True)
def isolated_quartz_home(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Keep every persisted-state path out of the developer's own `$HOME`.

    Session-scoped and autouse because these paths are read lazily, inside the code
    that needs them rather than when a runtime is built. A test that touched one
    directly would otherwise write into the real `~/.quartz`.
    """
    root = tmp_path_factory.mktemp("quartz-home")
    overrides = {
        "QUARTZ_DB_PATH": root / "quartz.db",
        "QUARTZ_CONFIG_FILE": root / "config.json",
        "SESSION_DIR": root / "sessions",
    }
    previous = {key: os.environ.get(key) for key in overrides}
    os.environ.update({key: str(path) for key, path in overrides.items()})
    try:
        yield
    finally:
        from quartz.storage import close_shared_dbs

        close_shared_dbs()
        # `monkeypatch` in a test has already restored its own value by now, so this
        # only has to put the process back the way it found it.
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class RecordingObserver(TurnObserver):
    """Records every turn event, so tests can assert on it.

    ``log`` keeps every event in call order as ``(name, payload)``, which is what
    ordering assertions use; the per-event lists are conveniences for the common
    "only this event matters" case.
    """

    def __init__(self) -> None:
        self.log: list[tuple[str, Any]] = []
        self.statuses: list[str | None] = []
        self.text_deltas: list[str] = []
        self.thinking_deltas: list[str] = []
        self.tool_calls: list[tuple[str, str]] = []
        self.tool_results: list[tuple[str, CellResult]] = []
        self.compactions: list[CompactionResult] = []
        self.bash_notices: list[str] = []
        self.steering: list[str] = []
        self.todos: list[list[dict[str, str]]] = []

    def on_status(self, label: str | None) -> None:
        self.log.append(("status", label))
        self.statuses.append(label)

    def on_text_delta(self, text: str) -> None:
        self.log.append(("text", text))
        self.text_deltas.append(text)

    def on_thinking_delta(self, text: str) -> None:
        self.log.append(("thinking", text))
        self.thinking_deltas.append(text)

    def on_tool_call(self, tool_call_id: str, code: str) -> None:
        self.log.append(("tool_call", (tool_call_id, code)))
        self.tool_calls.append((tool_call_id, code))

    def on_tool_result(self, tool_call_id: str, cell: CellResult) -> None:
        self.log.append(("tool_result", (tool_call_id, cell)))
        self.tool_results.append((tool_call_id, cell))

    def on_compaction(self, result: CompactionResult) -> None:
        self.log.append(("compaction", result))
        self.compactions.append(result)

    def on_bash_notice(self, notice: str) -> None:
        self.log.append(("bash_notice", notice))
        self.bash_notices.append(notice)

    def on_steering(self, text: str) -> None:
        self.log.append(("steering", text))
        self.steering.append(text)

    def on_todo(self, todos: list[dict[str, str]], *, plan_confirmed: bool = False) -> None:
        snapshot = [dict(item) for item in todos]
        self.log.append(("todo", snapshot))
        self.todos.append(snapshot)


@pytest.fixture(autouse=True)
def reset_transcript_palette() -> Iterator[None]:
    """A dock applies its theme palette globally; tests must not inherit it."""
    from quartz.tui.palette import ANSI_PALETTE, set_active_palette

    set_active_palette(ANSI_PALETTE)
    yield
    set_active_palette(ANSI_PALETTE)


class FakeStream:
    """Scripted provider stream: yields ``events`` and records closure.

    Every provider-level test needs one of these; the closure flag lets a test
    assert the loop released the stream without a bespoke class per file.
    """

    def __init__(self, events: Sequence[Any], *, delay_s: float = 0.0) -> None:
        self._events = events
        self._delay_s = delay_s
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[Any]:
        for event in self._events:
            if self.closed:
                return
            if self._delay_s > 0:
                await asyncio.sleep(self._delay_s)
            if self.closed:
                return
            yield event

    async def aclose(self) -> None:
        self.closed = True

    async def __aenter__(self) -> FakeStream:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()


def screen_host(screen: Any) -> Any:
    """Minimal Textual app whose only job is to push ``screen`` on mount."""
    from textual.app import App  # local: most tests never touch Textual

    class _Host(App[None]):
        def on_mount(self) -> None:
            self.push_screen(screen)

    return _Host()
