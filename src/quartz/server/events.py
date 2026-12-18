"""SSE event formatting and global notification broker for `quartz serve`."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Mapping


def format_sse(event: str, data: Mapping[str, object], *, event_id: str | None = None) -> str:
    """Encode a single Server-Sent Event frame."""
    lines: list[str] = []
    if event_id:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    payload = json.dumps(data, ensure_ascii=False)
    lines.append(f"data: {payload}")
    return "\n".join(lines) + "\n\n"


class EventBroker:
    """In-memory pub/sub broker for global notification SSE streams."""

    def __init__(self, *, max_queue_size: int = 512) -> None:
        self._max_queue_size = max_queue_size
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._notification_subs: set[asyncio.Queue[tuple[str, dict[str, object], str] | None]] = set()

    def close(self) -> None:
        """Signal all active notification SSE subscribers to exit cleanly."""
        self._closed = True
        for q in list(self._notification_subs):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(None)

    def close_threadsafe(self) -> None:
        """Wake and close all notification SSE streams safely from a signal handler."""
        self._closed = True
        loop = self._loop
        if loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self.close)
                return
        self.close()

    def publish_notification(self, event: str, data: Mapping[str, object]) -> str:
        ev_id = uuid.uuid4().hex[:12]
        payload: dict[str, object] = {"id": ev_id, "timestamp": time.time(), **data}
        frame = (event, payload, ev_id)
        for q in list(self._notification_subs):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(frame)
        return ev_id

    async def subscribe_notifications(self, *, ping_interval_s: float = 20.0) -> AsyncIterator[str]:
        if self._closed:
            return
        self._loop = asyncio.get_running_loop()
        q: asyncio.Queue[tuple[str, dict[str, object], str] | None] = asyncio.Queue(maxsize=self._max_queue_size)
        self._notification_subs.add(q)
        try:
            yield format_sse("connected", {"ok": True, "timestamp": time.time()})
            while not self._closed:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=ping_interval_s)
                    if item is None:
                        break
                    event, data, ev_id = item
                    yield format_sse(event, data, event_id=ev_id)
                except TimeoutError:
                    yield ": ping\n\n"
        finally:
            self._notification_subs.discard(q)
