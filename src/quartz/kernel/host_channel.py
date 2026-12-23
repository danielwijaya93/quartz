"""Host-bridge channel for the stateless kernel worker.

Everything about talking to the host process: writing frames out, holding
async and sync RPCs in flight, and resolving responses that come back on
stdin. Pure plumbing -- no execution semantics here.

Threading model: `_send` serializes on a lock because stdin responses arrive
on a reader thread while cells run elsewhere. The async pending map is only
touched from the event loop; the sync map has its own lock because it is
driven from arbitrary cell threads.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import io
import json
import os
import threading
from contextlib import suppress
from typing import Any

__all__ = [
    "HostChannel",
    "bind_cell_output",
    "current_cell_id",
    "install_stdio_shims",
    "unbind_cell_output",
]

_STDOUT_VAR: contextvars.ContextVar[io.StringIO | None] = contextvars.ContextVar("quartz_stdout", default=None)
_STDERR_VAR: contextvars.ContextVar[io.StringIO | None] = contextvars.ContextVar("quartz_stderr", default=None)
_CELL_ID_VAR: contextvars.ContextVar[str | None] = contextvars.ContextVar("quartz_cell_id", default=None)


class _ContextStreamProxy:
    """Routes writes to the active asyncio task's StringIO buffer if set."""

    def __init__(self, var: contextvars.ContextVar[io.StringIO | None], fallback: Any) -> None:
        self._var = var
        self._fallback = fallback

    def write(self, s: str) -> int:
        buf = self._var.get()
        return buf.write(s) if buf is not None else self._fallback.write(s)

    def flush(self) -> None:
        buf = self._var.get()
        if buf is not None:
            buf.flush()
        else:
            self._fallback.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._fallback, name)


def install_stdio_shims() -> None:
    """Wrap sys.stdout/sys.stderr with task-local proxies (idempotent)."""
    import sys

    if not isinstance(sys.stdout, _ContextStreamProxy):
        sys.stdout = _ContextStreamProxy(_STDOUT_VAR, sys.stdout)  # type: ignore[assignment]
    if not isinstance(sys.stderr, _ContextStreamProxy):
        sys.stderr = _ContextStreamProxy(_STDERR_VAR, sys.stderr)  # type: ignore[assignment]


class HostChannel:
    """Frame output and host RPC plumbing for one worker process."""

    def __init__(self, proto_out: Any | None = None, isolate_stdio: bool = False) -> None:
        if proto_out is not None:
            self._proto_out = proto_out
        else:
            proto_fd = os.dup(1)
            self._proto_out = os.fdopen(proto_fd, "w", encoding="utf-8", buffering=1)
            if isolate_stdio:
                devnull_fd = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(devnull_fd, 1)
                finally:
                    os.close(devnull_fd)

        self._send_lock = threading.Lock()
        self._host_pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._sync_host_lock = threading.Lock()
        self._sync_host_pending: dict[str, tuple[threading.Event, list[dict[str, Any]]]] = {}

    def send(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False)
        with self._send_lock:
            self._proto_out.write(line + "\n")
            self._proto_out.flush()

    async def rpc(self, method: str, params: dict[str, Any], timeout: float | None = 65.0) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        req_id = os.urandom(16).hex()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._host_pending[req_id] = fut
        try:
            self.send({"type": "host_request", "id": req_id, "method": method, "params": params})
            raw = await asyncio.wait_for(fut, timeout=timeout) if timeout is not None else await fut
        except asyncio.CancelledError, TimeoutError:
            self.send({"type": "host_cancel", "id": req_id})
            raise
        finally:
            self._host_pending.pop(req_id, None)
        if method.startswith("bash."):
            if not raw.get("ok"):
                err_type = raw.get("error_type")
                msg = str(raw.get("error", "Host bash RPC failed"))
                if err_type == "KeyError":
                    raise KeyError(msg)
                if err_type == "ValueError":
                    raise ValueError(msg)
                raise RuntimeError(msg)
            result = raw.get("result")
            return result if isinstance(result, dict) else {}
        return raw

    def rpc_sync(self, method: str, params: dict[str, Any], timeout: float | None = 30.0) -> dict[str, Any]:
        req_id = os.urandom(16).hex()
        ev = threading.Event()
        box: list[dict[str, Any]] = []
        with self._sync_host_lock:
            self._sync_host_pending[req_id] = (ev, box)
        try:
            self.send({"type": "host_request", "id": req_id, "method": method, "params": params})
            if not ev.wait(timeout=timeout):
                self.send({"type": "host_cancel", "id": req_id})
                raise TimeoutError(f"Host RPC {method!r} timed out")
            raw = box[0] if box else {}
        finally:
            with self._sync_host_lock:
                self._sync_host_pending.pop(req_id, None)
        if not raw.get("ok"):
            err_type = raw.get("error_type")
            msg = str(raw.get("error", f"Host RPC {method!r} failed"))
            if err_type == "ValueError":
                raise ValueError(msg)
            raise RuntimeError(msg)
        result = raw.get("result")
        return result if isinstance(result, dict) else {}

    def fail_pending(self, loop: asyncio.AbstractEventLoop, reason: str = "Host channel closed") -> None:
        """Fail all in-flight sync and async host RPCs (called on stdin EOF)."""
        with self._sync_host_lock:
            sync_entries = list(self._sync_host_pending.values())
        for ev, box in sync_entries:
            if not box:
                box.append({"ok": False, "error": reason})
            ev.set()

        def _fail_async() -> None:
            for fut in list(self._host_pending.values()):
                if not fut.done():
                    fut.set_exception(EOFError(reason))

        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_fail_async)

    def resolve_response(self, loop: asyncio.AbstractEventLoop, msg: dict[str, Any]) -> None:
        resp_id = str(msg.get("id") or "")
        with self._sync_host_lock:
            sync_entry = self._sync_host_pending.get(resp_id)
        if sync_entry is not None:
            ev, box = sync_entry
            box.append(msg)
            ev.set()
            return

        def _resolve() -> None:
            fut = self._host_pending.get(resp_id)
            if fut is not None and not fut.done():
                fut.set_result(msg)

        with suppress(RuntimeError):
            loop.call_soon_threadsafe(_resolve)


def current_cell_id() -> str | None:
    """The cell id the running task is executing under, if any."""
    return _CELL_ID_VAR.get()


def bind_cell_output(stdout_buf: io.StringIO, stderr_buf: io.StringIO) -> tuple[Any, Any]:
    """Point the stdout/stderr shims at *stdout_buf*/*stderr_buf* for this task."""
    tok_out = _STDOUT_VAR.set(stdout_buf)
    tok_err = _STDERR_VAR.set(stderr_buf)
    return tok_out, tok_err


def unbind_cell_output(tokens: tuple[Any, Any]) -> None:
    tok_out, tok_err = tokens
    _STDOUT_VAR.reset(tok_out)
    _STDERR_VAR.reset(tok_err)


def bind_cell_scope(cell_id: str) -> Any:
    """Name the cell id for this task; returns the reset token."""
    return _CELL_ID_VAR.set(cell_id)


def unbind_cell_scope(token: Any) -> None:
    _CELL_ID_VAR.reset(token)
