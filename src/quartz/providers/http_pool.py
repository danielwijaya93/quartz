"""Process-wide shared ``httpx2.AsyncClient`` pool.

Sharing one persistent client per event loop and timeout avoids duplicating SSL
contexts, socket pools, and memory across sessions while ensuring that closing one
session never tears down another session's active LLM stream.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import threading
import weakref
from typing import Any

import httpx2

from quartz.providers.config import resolve_http_timeout

__all__ = [
    "build_async_http_client",
    "close_shared_async_http_clients",
    "get_shared_async_http_client",
]

# Keep TLS connections warm across multi-second pauses between user turns
# (httpx default keepalive_expiry is only 5s, which drops sockets every turn).
_POOL_LIMITS = httpx2.Limits(
    max_connections=64,
    max_keepalive_connections=20,
    keepalive_expiry=60.0,
)
_HTTP2_AVAILABLE = importlib.util.find_spec("h2") is not None

_ASYNC_POOL_LOCK = threading.Lock()
_ASYNC_POOL: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[Any, ...], httpx2.AsyncClient]] = (
    weakref.WeakKeyDictionary()
)
_PENDING_CLOSE_TASKS: set[asyncio.Task[Any]] = set()


def _schedule_close_on_loop(target_lp: asyncio.AbstractEventLoop, client: httpx2.AsyncClient) -> None:
    task = target_lp.create_task(client.aclose())
    _PENDING_CLOSE_TASKS.add(task)
    task.add_done_callback(_PENDING_CLOSE_TASKS.discard)


def _timeout_key(timeout: httpx2.Timeout | float) -> tuple[Any, ...]:
    if isinstance(timeout, (int, float)):
        v = float(timeout)
        return (v, v, v, v)
    return (
        getattr(timeout, "connect", None),
        getattr(timeout, "read", None),
        getattr(timeout, "write", None),
        getattr(timeout, "pool", None),
    )


def build_async_http_client(
    timeout: httpx2.Timeout | float | None = None,
) -> httpx2.AsyncClient:
    """Create a tuned ``httpx2.AsyncClient`` with 60s keepalive and HTTP/2 when available."""
    resolved = resolve_http_timeout() if timeout is None else timeout
    return httpx2.AsyncClient(
        timeout=resolved,
        limits=_POOL_LIMITS,
        http2=_HTTP2_AVAILABLE,
    )


def get_shared_async_http_client(
    timeout: httpx2.Timeout | float | None = None,
) -> httpx2.AsyncClient:
    """Return a shared ``httpx2.AsyncClient`` keyed by running event loop and timeout."""
    loop = asyncio.get_running_loop()
    resolved = resolve_http_timeout() if timeout is None else timeout
    tkey = _timeout_key(resolved)
    with _ASYNC_POOL_LOCK:
        closed_loops = [lp for lp in _ASYNC_POOL if lp.is_closed()]
        for lp in closed_loops:
            _ASYNC_POOL.pop(lp, None)
        per_loop = _ASYNC_POOL.get(loop)
        if per_loop is not None:
            client = per_loop.get(tkey)
            if client is not None and not getattr(client, "is_closed", False):
                return client
        else:
            per_loop = {}
            _ASYNC_POOL[loop] = per_loop
        client = httpx2.AsyncClient(
            timeout=resolved,
            limits=_POOL_LIMITS,
            http2=_HTTP2_AVAILABLE,
        )
        per_loop[tkey] = client
        return client


async def close_shared_async_http_clients() -> None:
    """Close clients owned by the current loop and drop closed/cross-loop entries safely."""
    current_loop = asyncio.get_running_loop()
    to_close_here: list[httpx2.AsyncClient] = []
    other_loops: list[tuple[asyncio.AbstractEventLoop, list[httpx2.AsyncClient]]] = []
    with _ASYNC_POOL_LOCK:
        for lp, per_loop in list(_ASYNC_POOL.items()):
            clients = list(per_loop.values())
            _ASYNC_POOL.pop(lp, None)
            if lp is current_loop:
                to_close_here.extend(clients)
            elif not lp.is_closed() and lp.is_running():
                other_loops.append((lp, clients))
    for client in to_close_here:
        with contextlib.suppress(Exception):
            await client.aclose()
    for lp, clients in other_loops:
        for client in clients:
            with contextlib.suppress(RuntimeError):
                lp.call_soon_threadsafe(_schedule_close_on_loop, lp, client)
