"""SSE event formatting and global notification broker for `quartz serve`."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any


def format_sse(event: str, data: dict[str, Any], *, event_id: str | None = None) -> str:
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
        self._notification_subs: set[asyncio.Queue[tuple[str, dict[str, Any], str]]] = set()

    def publish_notification(self, event: str, data: dict[str, Any]) -> str:
        ev_id = uuid.uuid4().hex[:12]
        payload = {"id": ev_id, "timestamp": time.time(), **data}
        frame = (event, payload, ev_id)
        for q in list(self._notification_subs):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(frame)
        return ev_id

    async def subscribe_notifications(self, *, ping_interval_s: float = 20.0) -> AsyncIterator[str]:
        q: asyncio.Queue[tuple[str, dict[str, Any], str]] = asyncio.Queue(maxsize=self._max_queue_size)
        self._notification_subs.add(q)
        try:
            yield format_sse("connected", {"ok": True, "timestamp": time.time()})
            while True:
                try:
                    event, data, ev_id = await asyncio.wait_for(q.get(), timeout=ping_interval_s)
                    yield format_sse(event, data, event_id=ev_id)
                except TimeoutError:
                    yield ": ping\n\n"
        finally:
            self._notification_subs.discard(q)
