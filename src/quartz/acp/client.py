"""Async ACP client: one agent subprocess over stdio JSON-RPC.

The client owns a single `agy acp` (or compatible ACP agent) process:
spawn, newline-delimited JSON-RPC framing, request/response
correlation, `session/update` notification dispatch, and reverse
requests from the agent (`session/request_permission`). It knows
nothing about Quartz sessions or permission *policy* -- callers inject
an update sink and a permission callback.

Framing note: agent notifications can be far larger than asyncio's
default 64 KiB stream limit (slash-command catalogs alone exceed it),
so the subprocess reader is created with a multi-megabyte limit.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import itertools
import json
import logging
import os
import signal
from collections import deque
from collections.abc import Callable, Sequence
from typing import Any

from quartz.acp.types import PermissionDecision, PermissionOption, PermissionRequest

logger = logging.getLogger(__name__)

_READ_LIMIT_BYTES = 16 * 1024 * 1024
_STDERR_TAIL_BYTES = 64 * 1024
_STOP_REASON_KEYS = ("stopReason", "stop_reason")

SessionUpdateSink = Callable[[str, dict[str, Any]], None]
PermissionHandler = Callable[[PermissionRequest], PermissionDecision]


class AcpClientError(RuntimeError):
    """A JSON-RPC error response from the agent."""

    def __init__(self, message: str, *, code: int | None = None, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


@dataclasses.dataclass(frozen=True)
class InitializeResult:
    protocol_version: int | None = None
    agent_name: str | None = None
    agent_version: str | None = None
    auth_method_ids: tuple[str, ...] = ()
    raw: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class SessionResult:
    session_id: str
    models: tuple[str, ...] = ()
    current_model_id: str | None = None
    modes: tuple[str, ...] = ()
    current_mode_id: str | None = None
    config_options: tuple[dict[str, Any], ...] = ()


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _parse_session_result(raw: dict[str, Any]) -> SessionResult:
    models_obj = _as_dict(raw.get("models"))
    model_ids: list[str] = []
    for item in models_obj.get("availableModels") or []:
        if isinstance(item, dict) and isinstance(item.get("modelId"), str):
            model_ids.append(item["modelId"])
    modes_obj = _as_dict(raw.get("modes"))
    mode_ids = [
        str(item["id"])
        for item in (modes_obj.get("availableModes") or [])
        if isinstance(item, dict) and item.get("id") is not None
    ]
    config_options = tuple(o for o in (raw.get("configOptions") or []) if isinstance(o, dict))
    return SessionResult(
        session_id=str(raw.get("sessionId") or raw.get("session_id") or ""),
        models=tuple(model_ids),
        current_model_id=str(models_obj["currentModelId"]) if models_obj.get("currentModelId") else None,
        modes=tuple(mode_ids),
        current_mode_id=str(modes_obj["currentModeId"]) if modes_obj.get("currentModeId") else None,
        config_options=config_options,
    )


class AgyAcpClient:
    """One ACP agent subprocess and its in-flight JSON-RPC state."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: str | os.PathLike[str] | None = None,
        on_update: SessionUpdateSink | None = None,
        permission_handler: PermissionHandler | None = None,
    ) -> None:
        self._argv = tuple(argv)
        self._cwd = cwd
        self._on_update = on_update
        self._permission_handler = permission_handler
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._reverse_tasks: set[asyncio.Task[None]] = set()
        self._pending: dict[Any, asyncio.Future[dict[str, Any]]] = {}
        # session_id -> {reverse_request_id: raw_id}; answered on cancel.
        self._pending_permissions: dict[str, dict[Any, Any]] = {}
        self._cancel_timed_out_sessions: set[str] = set()
        self._ids = itertools.count(1)
        self._write_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._stderr_chunks: deque[bytes] = deque()
        self._stderr_bytes = 0
        self.initialize_result: InitializeResult | None = None

    # -- lifecycle -----------------------------------------------------

    @property
    def is_alive(self) -> bool:
        return (
            self._proc is not None
            and self._proc.returncode is None
            and self._reader_task is not None
            and not self._reader_task.done()
        )

    def stderr_tail(self) -> str:
        return b"".join(self._stderr_chunks).decode("utf-8", errors="replace")[-4000:]

    async def start(self) -> None:
        async with self._start_lock:
            await self._start_locked()

    async def _start_locked(self) -> None:
        if self.is_alive:
            return
        self._proc = await asyncio.create_subprocess_exec(
            *self._argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self._cwd) if self._cwd else None,
            limit=_READ_LIMIT_BYTES,
            start_new_session=True,
        )
        self._reader_task = asyncio.create_task(self._read_loop(), name="acp-read")
        self._stderr_task = asyncio.create_task(self._stderr_loop(), name="acp-stderr")

    def kill_sync(self) -> None:
        """Synchronously kill the process group (dead-loop teardown fallback)."""
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        for task in list(self._reverse_tasks):
            task.cancel()
        background = [t for t in (self._reader_task, self._stderr_task) if t is not None]
        background += list(self._reverse_tasks)
        self._reader_task = None
        self._stderr_task = None
        self._reverse_tasks.clear()
        if background:
            await asyncio.gather(*background, return_exceptions=True)
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.cancel()
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except TimeoutError:
                # Kill the process group directly: kill_sync() reads
                # self._proc, which close() has already cleared.
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)

    # -- framing ---------------------------------------------------------

    async def _send_obj(self, obj: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise AcpClientError("ACP agent process is not running")
        line = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + chr(10)).encode("utf-8")
        async with self._write_lock:
            try:
                proc.stdin.write(line)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise AcpClientError(
                    f"ACP agent pipe broken while sending {obj.get('method', 'response')}: {exc}"
                ) from exc

    async def _stderr_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            async for chunk in proc.stderr:
                self._stderr_chunks.append(chunk)
                self._stderr_bytes += len(chunk)
                while self._stderr_bytes > _STDERR_TAIL_BYTES and self._stderr_chunks:
                    self._stderr_bytes -= len(self._stderr_chunks.popleft())
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("ACP stderr drain ended", exc_info=True)

    async def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            async for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("ACP agent sent non-JSON line: %r", line[:200])
                    continue
                if isinstance(msg, dict):
                    self._dispatch(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("ACP reader ended", exc_info=True)
        finally:
            self._fail_pending()

    def _fail_pending(self) -> None:
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(AcpClientError("ACP agent process ended unexpectedly"))

    def _dispatch(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if method is not None and msg.get("id") is not None:
            task = asyncio.create_task(self._handle_reverse(msg))
            self._reverse_tasks.add(task)
            task.add_done_callback(self._reverse_tasks.discard)
            return
        if method is not None:
            self._handle_notification(str(method), _as_dict(msg.get("params")))
            return
        fut = self._pending.pop(msg.get("id"), None)
        if fut is None or fut.done():
            return
        error = msg.get("error")
        if isinstance(error, dict):
            fut.set_exception(
                AcpClientError(
                    str(error.get("message") or "ACP agent error"),
                    code=error.get("code") if isinstance(error.get("code"), int) else None,
                    data=error.get("data"),
                )
            )
        else:
            fut.set_result(_as_dict(msg.get("result")))

    def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update" or self._on_update is None:
            return
        try:
            self._on_update(str(params.get("sessionId") or ""), _as_dict(params.get("update")))
        except Exception:
            logger.debug("ACP session update sink failed", exc_info=True)

    async def _handle_reverse(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = _as_dict(msg.get("params"))
        try:
            if method == "session/request_permission":
                result = self._answer_permission(req_id, params)
                await self._send_obj({"jsonrpc": "2.0", "id": req_id, "result": result})
            else:
                error: dict[str, Any] = {"code": -32601, "message": f"Method not supported by this client: {method}"}
                await self._send_obj({"jsonrpc": "2.0", "id": req_id, "error": error})
        except Exception:
            logger.debug("Failed to answer ACP reverse request %r", method, exc_info=True)

    def _answer_permission(self, req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        session_id = str(params.get("sessionId") or "")
        tool_call = _as_dict(params.get("toolCall"))
        options = tuple(
            PermissionOption(
                option_id=str(o["optionId"]),
                kind=str(o.get("kind") or ""),
                name=str(o.get("name") or ""),
            )
            for o in (params.get("options") or [])
            if isinstance(o, dict) and o.get("optionId") is not None
        )
        request = PermissionRequest(
            session_id=session_id,
            tool_call_id=str(tool_call.get("toolCallId") or tool_call.get("tool_call_id") or ""),
            title=str(tool_call.get("title") or ""),
            kind=str(tool_call.get("kind") or ""),
            options=options,
        )
        # The handler is synchronous, so this entry only exists for the
        # duration of the decision below; tracking it keeps cancel()
        # correct if handlers ever become awaitable.
        self._pending_permissions.setdefault(session_id, {})[req_id] = req_id
        try:
            handler = self._permission_handler
            decision = handler(request) if handler is not None else PermissionDecision.cancelled()
        except Exception:
            logger.debug("ACP permission handler failed", exc_info=True)
            decision = PermissionDecision.cancelled()
        finally:
            pending = self._pending_permissions.get(session_id)
            if pending is not None:
                pending.pop(req_id, None)
        return decision.to_wire()

    async def _cancel_pending_permissions(self, session_id: str) -> None:
        pending = self._pending_permissions.pop(session_id, {})
        for raw_id in pending.values():
            with contextlib.suppress(Exception):
                await self._send_obj(
                    {"jsonrpc": "2.0", "id": raw_id, "result": PermissionDecision.cancelled().to_wire()}
                )

    # -- requests --------------------------------------------------------

    async def request(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None
    ) -> dict[str, Any]:
        if not self.is_alive:
            await self.start()
        req_id = next(self._ids)
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await self._send_obj({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
            if timeout is not None:
                return await asyncio.wait_for(fut, timeout=timeout)
            return await fut
        finally:
            self._pending.pop(req_id, None)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        with contextlib.suppress(Exception):
            await self._send_obj({"jsonrpc": "2.0", "method": method, "params": params or {}})

    async def initialize(
        self, *, client_name: str = "quartz", client_version: str = "0", timeout: float = 30.0
    ) -> InitializeResult:
        result = await self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": client_name, "version": client_version},
            },
            timeout=timeout,
        )
        agent_info = _as_dict(result.get("agentInfo"))
        auth_ids = tuple(
            str(m["id"]) for m in (result.get("authMethods") or []) if isinstance(m, dict) and m.get("id") is not None
        )
        self.initialize_result = InitializeResult(
            protocol_version=result.get("protocolVersion") if isinstance(result.get("protocolVersion"), int) else None,
            agent_name=str(agent_info["name"]) if agent_info.get("name") else None,
            agent_version=str(agent_info["version"]) if agent_info.get("version") else None,
            auth_method_ids=auth_ids,
            raw=result,
        )
        return self.initialize_result

    async def new_session(self, cwd: str, *, mcp_servers: Sequence[dict[str, Any]] = ()) -> SessionResult:
        result = await self.request("session/new", {"cwd": cwd, "mcpServers": list(mcp_servers)}, timeout=60.0)
        return _parse_session_result(result)

    async def resume_session(self, session_id: str, cwd: str) -> SessionResult:
        result = await self.request(
            "session/resume", {"sessionId": session_id, "cwd": cwd, "mcpServers": []}, timeout=60.0
        )
        parsed = _parse_session_result(result)
        return dataclasses.replace(parsed, session_id=parsed.session_id or session_id)

    async def set_config_option(self, session_id: str, config_id: str, value: str) -> tuple[dict[str, Any], ...]:
        result = await self.request(
            "session/set_config_option",
            {"sessionId": session_id, "configId": config_id, "value": value},
            timeout=30.0,
        )
        return tuple(o for o in (result.get("configOptions") or []) if isinstance(o, dict))

    async def set_mode(self, session_id: str, mode_id: str) -> None:
        await self.request("session/set_mode", {"sessionId": session_id, "modeId": mode_id}, timeout=30.0)

    async def cancel(self, session_id: str) -> None:
        await self._cancel_pending_permissions(session_id)
        await self.notify("session/cancel", {"sessionId": session_id})

    async def _cancel_and_await_grace(
        self,
        session_id: str,
        task: asyncio.Task[dict[str, Any]],
        cancel_grace_s: float,
    ) -> dict[str, Any] | None:
        """Send `session/cancel` once and wait at most one grace window.

        Returns the agent's response dict if it answered within the grace,
        or ``None`` if the grace expired (marking the session
        cancel-timed-out so the caller evicts the wedged subprocess).
        Nested cancellation before the agent answers also marks the session.
        """
        responded = False
        try:
            await self.cancel(session_id)
            result = await asyncio.wait_for(asyncio.shield(task), timeout=max(cancel_grace_s, 0.1))
            responded = True
            return result
        except TimeoutError:
            return None
        except AcpClientError:
            responded = True
            return None
        finally:
            if not responded and not task.done():
                self._mark_cancel_timed_out(session_id, task)

    async def prompt(
        self,
        session_id: str,
        blocks: Sequence[dict[str, Any]],
        *,
        timeout: float | None = None,
        cancel_grace_s: float = 3.0,
        abort_event: asyncio.Event | None = None,
    ) -> str:
        """Run one prompt turn; returns the stop reason string.

        Single owner of prompt cancellation: handles `abort_event`,
        `timeout`, and external task cancellation with at most one
        `session/cancel` and one `cancel_grace_s` wait. If the grace
        expires (or cancellation interrupts the wait), the session is
        marked cancel-timed-out so the caller evicts the wedged process.
        """
        if abort_event is not None and abort_event.is_set():
            raise asyncio.CancelledError()
        task: asyncio.Task[dict[str, Any]] = asyncio.create_task(
            self.request("session/prompt", {"sessionId": session_id, "prompt": list(blocks)})
        )
        abort_task: asyncio.Task[bool] | None = (
            asyncio.create_task(abort_event.wait()) if abort_event is not None else None
        )
        wait_set: set[asyncio.Task[Any]] = {task}
        if abort_task is not None:
            wait_set.add(abort_task)
        try:
            done, _pending = await asyncio.wait(
                wait_set,
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            if abort_task is not None:
                abort_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await abort_task
            if not task.done():
                await self._cancel_and_await_grace(session_id, task, cancel_grace_s)
            raise
        finally:
            if abort_task is not None and not abort_task.done():
                abort_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await abort_task

        if task in done:
            result = task.result()
        elif abort_task is not None and abort_task in done:
            res = await self._cancel_and_await_grace(session_id, task, cancel_grace_s)
            if res is None:
                raise asyncio.CancelledError()
            result = res
        else:
            await self._cancel_and_await_grace(session_id, task, cancel_grace_s)
            raise AcpClientError(f"ACP prompt timed out after {timeout}s") from None

        for key in _STOP_REASON_KEYS:
            if isinstance(result.get(key), str):
                return str(result[key])
        return ""

    def _mark_cancel_timed_out(self, session_id: str, task: asyncio.Task[dict[str, Any]]) -> None:
        self._cancel_timed_out_sessions.add(session_id)

        def _clear(done_task: asyncio.Task[dict[str, Any]], sid: str = session_id) -> None:
            self._cancel_timed_out_sessions.discard(sid)
            if not done_task.cancelled():
                with contextlib.suppress(Exception):
                    done_task.exception()

        task.add_done_callback(_clear)

    def consume_cancel_timed_out(self, session_id: str) -> bool:
        """True (once) if this session's last cancel outlived the grace window."""
        if session_id in self._cancel_timed_out_sessions:
            self._cancel_timed_out_sessions.discard(session_id)
            return True
        return False

    def is_session_cancelling(self, session_id: str) -> bool:
        return session_id in self._cancel_timed_out_sessions

    async def close_session(self, session_id: str) -> None:
        with contextlib.suppress(Exception):
            await self.request("session/close", {"sessionId": session_id}, timeout=5.0)
