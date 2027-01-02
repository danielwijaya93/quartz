"""Test double conforming to the `Kernel` protocol."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from quartz.kernel.base import CellResult
from quartz.kernel.types import DEFAULT_CELL_TIMEOUT_S


class FakeKernel:
    """In-memory stand-in for `Kernel` conforming to `Kernel(Protocol)`."""

    def __init__(self, cwd: Path | None = None) -> None:
        self.cwd = (cwd or Path.cwd()).resolve()
        self.started = False
        self.closed = False
        self.configured: dict[str, Any] = {}
        self.events: list[dict[str, Any]] = []
        self.cells: list[tuple[str, CellResult]] = []
        self.timeouts: list[float | None] = []
        self.restart_notice: str | None = None
        self.helpers: dict[str, Any] = {}
        self._todo_handler: Any = None

    def set_todo_handler(self, handler: Any) -> None:
        self._todo_handler = handler

    def start(self, timeout: float = 10.0) -> None:
        self.started = True

    def close(self) -> None:
        self.closed = True

    def restart(self) -> None:
        self.started = True

    def configure(
        self,
        *,
        headless: bool | None = None,
        **kwargs: Any,
    ) -> None:
        if headless is not None:
            self.configured["headless"] = headless
        self.configured.update(kwargs)

    async def exec_cell(self, code: str, timeout: float | None = DEFAULT_CELL_TIMEOUT_S) -> CellResult:
        self.timeouts.append(timeout)
        res = CellResult(ok=True, stdout="", stderr="", result=None)
        self.cells.append((code, res))
        return res

    async def wait_event(self, timeout: float | None = None) -> bool:
        if not self.events:
            await asyncio.sleep(0.1 if timeout is None else timeout)
        return bool(self.events)

    def interrupt(self) -> None:
        pass

    def drain_events(self) -> list[dict[str, Any]]:
        ev = self.events[:]
        self.events.clear()
        return ev

    def peek_events(self) -> list[dict[str, Any]]:
        return list(self.events)

    def has_pending_events(self) -> bool:
        return bool(self.events)

    def consume_restart_notice(self) -> str | None:
        notice = self.restart_notice
        self.restart_notice = None
        return notice

    def list_helpers(self, timeout: float = 5.0) -> dict[str, Any]:
        return dict(self.helpers)
