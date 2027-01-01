"""Stdio JSON-RPC 2.0 ACP server exposing the core Python Quartz coding agent.

Allows ``quartz-go channel`` (or any ACP client) to drive Quartz sessions over
stdin/stdout using the exact same Agent Client Protocol as external agents like
``agy acp`` — eliminating duplicate channel gateway code in Python.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quartz import __version__
from quartz.bootstrap import BootstrapOptions, build_runtime
from quartz.core.background import format_bash_events
from quartz.core.loop import AbortSignal
from quartz.core.runtime import AgentRuntime
from quartz.core.turn import TurnStatus, TurnView, run_interactive_turn
from quartz.errors import SessionNotFoundError
from quartz.kernel.base import CellResult
from quartz.settings import load_settings

logger = logging.getLogger("quartz.acp_server")

__all__ = ["AcpServer", "_handle_acp_serve_cli"]

_CODE_PREVIEW_CHARS = 100
_OUTPUT_PREVIEW_CHARS = 4000
# Internal marker block the Go gateway adds to synthetic background-wake
# prompts. The ACP server uses it to short-circuit empty wakes (nothing
# pending) without spending a model turn.
_INTERNAL_WAKE_MARKER = "quartz-internal-wake"


def _no_reply_enabled() -> bool:
    try:
        return bool(load_settings().no_reply_enabled)
    except Exception:
        return False


def _code_title(code: str) -> str:
    """Extract a concise single-line title from an ipython cell."""
    for raw_line in code.splitlines():
        line = raw_line.strip()
        if line and not line.startswith("#"):
            if len(line) > _CODE_PREVIEW_CHARS:
                return line[: _CODE_PREVIEW_CHARS - 1] + "…"
            return line
    return "ipython"


def _attachment_meta(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize attach_file cell metadata for ACP `_meta` forwarding.

    Entries without a path are dropped; missing fields stay empty and are
    resolved downstream (filename from path, MIME from extension).
    """
    out: list[dict[str, Any]] = []
    for f in files:
        if not isinstance(f, dict):
            continue
        path = str(f.get("path") or "").strip()
        if not path:
            continue
        size = f.get("size")
        out.append(
            {
                "path": path,
                "name": str(f.get("name") or ""),
                "mime_type": str(f.get("mime_type") or ""),
                "size": size if isinstance(size, int) else 0,
            }
        )
    return out


def _blocks_to_user_content(blocks: list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    """Convert ACP prompt blocks into OpenAI-compatible user message content."""
    text_parts: list[str] = []
    image_parts: list[dict[str, Any]] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "")
        if btype == "text":
            txt = str(block.get("text") or "")
            if txt:
                text_parts.append(txt)
        elif btype == "image":
            data = str(block.get("data") or "").strip()
            if not data:
                continue
            mime = str(block.get("mimeType") or "image/png").strip() or "image/png"
            image_parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}})
    joined = "\n".join(text_parts)
    if not image_parts:
        return joined
    parts: list[dict[str, Any]] = []
    if joined:
        parts.append({"type": "text", "text": joined})
    parts.extend(image_parts)
    return parts


class _AcpTurnView(TurnView):
    """TurnView that streams Quartz turn events as ACP ``session/update`` notifications."""

    def __init__(self, session_id: str, emit: Callable[[str, dict[str, Any]], None]) -> None:
        super().__init__()
        self._session_id = session_id
        self._emit = emit

    def on_text_delta(self, text: str) -> None:
        if not text:
            return
        self.streamed_any[0] = True
        self._emit(
            self._session_id,
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            },
        )

    def show_final(self, answer: str) -> None:
        if answer and not self.streamed_any[0]:
            self.streamed_any[0] = True
            self._emit(
                self._session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": answer},
                },
            )

    def on_tool_call(self, tool_call_id: str, code: str) -> None:
        self._emit(
            self._session_id,
            {
                "sessionUpdate": "tool_call",
                "toolCallId": tool_call_id,
                "title": _code_title(code),
                "kind": "execute",
                "status": "in_progress",
                "rawInput": {"code": code},
            },
        )

    def on_tool_result(self, tool_call_id: str, cell: CellResult) -> None:
        formatted = cell.format_for_model()
        if len(formatted) > _OUTPUT_PREVIEW_CHARS:
            formatted = formatted[:_OUTPUT_PREVIEW_CHARS] + "\n…[truncated]"
        update: dict[str, Any] = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": tool_call_id,
            "status": "completed" if cell.ok else "failed",
            "content": [{"type": "content", "content": {"type": "text", "text": formatted}}],
        }
        attachments = _attachment_meta(cell.files)
        if attachments:
            # Quartz-specific extension (ACP `_meta`): files recorded via
            # attach_file during this cell, forwarded so channel gateways
            # (e.g. email) can attach them to the turn's reply. Standard
            # ACP clients ignore `_meta`.
            update["_meta"] = {"quartzAttachments": attachments}
        self._emit(self._session_id, update)


@dataclasses.dataclass
class _SessionSlot:
    runtime: AgentRuntime
    lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)
    abort: AbortSignal | None = None
    bg_task: asyncio.Task[None] | None = None
    # Signature of the pending-event batch already announced via a
    # `quartz_bg_wake` update; reset once a turn drains the queue.
    bg_wake_signature: tuple[tuple[str, ...], ...] | None = None
    # Last (pending, next_due) state written to the wake file.
    wake_state: tuple[bool, float | None] = (False, None)


class AcpServer:
    """Newline-delimited JSON-RPC 2.0 ACP server backed by Python ``AgentRuntime``."""

    def __init__(
        self,
        *,
        default_cwd: Path,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        runtime_builder: Callable[[BootstrapOptions], tuple[AgentRuntime, bool]] = build_runtime,
        write_line: Callable[[str], None] | None = None,
    ) -> None:
        self._default_cwd = default_cwd
        self._provider = provider
        self._model = model
        self._effort = effort
        self._build_runtime = runtime_builder
        self._write_line = write_line or self._default_write_line
        self._sessions: dict[str, _SessionSlot] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    @staticmethod
    def _default_write_line(line: str) -> None:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    def _send(self, payload: dict[str, Any]) -> None:
        self._write_line(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    def _send_result(self, req_id: Any, result: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _send_error(self, req_id: Any, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    def _emit_update(self, session_id: str, update: dict[str, Any]) -> None:
        self._send(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": session_id, "update": update},
            }
        )

    @staticmethod
    def _wake_dir() -> Path:
        override = os.environ.get("QUARTZ_WAKE_DIR", "").strip()
        return Path(override).expanduser() if override else Path.home() / ".quartz" / "wakes"

    @classmethod
    def _wake_file_path(cls, session_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)
        return cls._wake_dir() / f"{safe}.json"

    def _write_wake_file(self, session_id: str, slot: _SessionSlot, *, pending: bool, next_due: float | None) -> None:
        """Persist (pending, next_due) for the gateway's reconciling scan.

        The wake file is the durable record that lets the Go gateway start a
        wake turn even when this process is dead (next_due passed while down)
        or a push was lost. Written atomically, only when the state changes.
        """
        state = (pending, next_due)
        if state == slot.wake_state:
            return
        previous = slot.wake_state
        slot.wake_state = state
        if not pending and next_due is None and previous == (False, None):
            return  # initial empty state before any cron/event: nothing to record
        payload = {
            "session_id": session_id,
            "pending": pending,
            "next_due": next_due,
            "updated_at": time.time(),
        }
        try:
            path = self._wake_file_path(session_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            logger.debug("ACP wake file write failed for session %s", session_id, exc_info=True)

    @staticmethod
    def _next_cron_due(kernel: Any) -> float | None:
        jobs_fn = getattr(kernel, "running_bash_jobs", None)
        if not callable(jobs_fn):
            return None
        try:
            dues = [
                float(job["next_run_at"])
                for job in jobs_fn()
                if isinstance(job, dict) and job.get("kind") == "cron" and job.get("next_run_at") is not None
            ]
        except Exception:
            return None
        return min(dues) if dues else None

    def _ensure_bg_watcher(self, session_id: str, slot: _SessionSlot) -> None:
        """Start the idle background-event watcher for *slot* if not running."""
        if slot.bg_task is not None and not slot.bg_task.done():
            return
        slot.bg_task = asyncio.create_task(self._bg_watcher_loop(session_id, slot))

    @staticmethod
    def _cancel_bg_watcher(slot: _SessionSlot) -> None:
        if slot.bg_task is not None and not slot.bg_task.done():
            slot.bg_task.cancel()
        slot.bg_task = None

    async def _bg_watcher_loop(self, session_id: str, slot: _SessionSlot) -> None:
        """Announce idle kernel events so the client can start a wake turn.

        The TUI native dock runs an equivalent watcher that starts a follow-up
        turn itself. Over ACP the gateway owns email delivery and only runs
        turns in response to a prompt, so while the session is idle this
        watcher (a) maintains the durable wake file the gateway scans as a
        safety net, and (b) pushes one ``quartz_bg_wake`` update per new
        pending batch for immediate delivery. Events stay queued (peek only);
        the wake turn drains and injects them through the normal loop path.
        While a turn is running this watcher stays silent because the loop
        drains events between iterations.
        """
        while self._sessions.get(session_id) is slot:
            kernel = slot.runtime.kernel
            try:
                peek = getattr(kernel, "peek_events", None)
                pending_events = [dict(e) for e in peek()] if callable(peek) else []
            except Exception:
                logger.debug("ACP bg watcher peek failed for session %s", session_id, exc_info=True)
                pending_events = []
            pending = bool(pending_events)
            self._write_wake_file(session_id, slot, pending=pending, next_due=self._next_cron_due(kernel))
            if not pending:
                slot.bg_wake_signature = None
            elif not slot.lock.locked():
                notice = format_bash_events(pending_events)
                if notice:
                    signature = tuple(
                        (
                            str(e.get("event", "")),
                            str(e.get("id", "")),
                            str(e.get("pid", "")),
                            str(e.get("runs", "")),
                            str(e.get("fired_at", "")),
                            str(e.get("duration", "")),
                        )
                        for e in pending_events
                    )
                    if signature != slot.bg_wake_signature:
                        slot.bg_wake_signature = signature
                        self._emit_update(session_id, {"sessionUpdate": "quartz_bg_wake", "notice": notice})
            try:
                wait_event = getattr(kernel, "wait_event", None)
                if callable(wait_event) and not pending:
                    # Sleep until the first event lands (or timeout). When
                    # events are already pending, wait_event would return
                    # instantly, so timer-poll instead until a turn drains it.
                    await wait_event(timeout=0.25)
                    await asyncio.sleep(0.01)
                else:
                    await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(0.25)

    def _resolve_cwd(self, params: dict[str, Any]) -> Path:
        raw = str(params.get("cwd") or "").strip()
        return Path(raw).expanduser() if raw else self._default_cwd

    def _open_session(self, cwd: Path, *, resume_id: str | None = None) -> _SessionSlot:
        opts = BootstrapOptions(
            cwd=cwd,
            provider=self._provider,
            model=self._model,
            effort=self._effort,
            resume_id=resume_id,
            plain_output=True,
            origin="channel",
            channel=True,
            shared_host_mcp=True,
        )
        rt, _resumed = self._build_runtime(opts)
        slot = _SessionSlot(runtime=rt)
        self._sessions[rt.active_session.id] = slot
        return slot

    def _session_payload(self, rt: AgentRuntime) -> dict[str, Any]:
        return {
            "sessionId": rt.active_session.id,
            "models": {"currentModelId": rt.model, "availableModels": []},
            "modes": {"currentModeId": "auto", "availableModes": [{"id": "auto", "name": "Auto"}]},
            "configOptions": [],
        }

    async def handle_message(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        raw_params = msg.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        if not isinstance(method, str):
            return

        if method == "session/cancel":
            self._handle_cancel(params)
            return

        if method == "session/prompt":
            task = asyncio.create_task(self._handle_prompt(req_id, params))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return

        await self._dispatch_sync_request(req_id, method, params)

    async def _dispatch_sync_request(self, req_id: Any, method: str, params: dict[str, Any]) -> None:
        try:
            await self._route_sync_method(req_id, method, params)
        except Exception as exc:
            logger.exception("ACP request %s failed", method)
            if req_id is not None:
                self._send_error(req_id, -32000, str(exc))

    async def _route_sync_method(self, req_id: Any, method: str, params: dict[str, Any]) -> None:
        if method == "initialize":
            self._send_result(
                req_id,
                {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "quartz", "version": __version__},
                    "agentCapabilities": {"loadSession": True},
                    "authMethods": [],
                },
            )
            return
        if method == "session/new":
            slot = await asyncio.to_thread(self._open_session, self._resolve_cwd(params))
            self._ensure_bg_watcher(slot.runtime.active_session.id, slot)
            self._send_result(req_id, self._session_payload(slot.runtime))
            return
        if method in ("session/load", "session/resume"):
            await self._handle_load(req_id, params)
            return
        if method == "session/close":
            await self._handle_close(req_id, params)
            return
        if method == "session/set_mode":
            self._send_result(req_id, {})
            return
        if method == "session/set_config_option":
            self._send_result(req_id, {"configOptions": []})
            return
        if req_id is not None:
            self._send_error(req_id, -32601, f"Method not found: {method}")

    async def _handle_load(self, req_id: Any, params: dict[str, Any]) -> None:
        sid = str(params.get("sessionId") or "").strip()
        if not sid:
            self._send_error(req_id, -32602, "sessionId is required")
            return
        existing = self._sessions.get(sid)
        if existing is not None:
            self._ensure_bg_watcher(sid, existing)
            self._send_result(req_id, self._session_payload(existing.runtime))
            return
        try:
            slot = await asyncio.to_thread(self._open_session, self._resolve_cwd(params), resume_id=sid)
        except SessionNotFoundError as exc:
            self._send_error(req_id, -32002, str(exc))
            return
        self._ensure_bg_watcher(sid, slot)
        self._send_result(req_id, self._session_payload(slot.runtime))

    async def _handle_close(self, req_id: Any, params: dict[str, Any]) -> None:
        sid = str(params.get("sessionId") or "").strip()
        slot = self._sessions.pop(sid, None)
        if slot is not None:
            self._cancel_bg_watcher(slot)
            if slot.abort is not None:
                slot.abort.trigger("session closed")
            with contextlib.suppress(Exception):
                slot.runtime.kernel.close()
        self._send_result(req_id, {})

    def _handle_cancel(self, params: dict[str, Any]) -> None:
        sid = str(params.get("sessionId") or "").strip()
        slot = self._sessions.get(sid)
        if slot is not None and slot.abort is not None:
            slot.abort.trigger("cancelled by ACP client")

    async def _handle_prompt(self, req_id: Any, params: dict[str, Any]) -> None:
        sid = str(params.get("sessionId") or "").strip()
        slot = self._sessions.get(sid)
        if slot is None:
            self._send_error(req_id, -32002, f"Unknown session: {sid}")
            return
        self._ensure_bg_watcher(sid, slot)
        raw_blocks = params.get("prompt")
        blocks = [b for b in raw_blocks if isinstance(b, dict)] if isinstance(raw_blocks, list) else []
        is_internal_wake = any(
            b.get("type") == "text" and str(b.get("text", "")).strip() == _INTERNAL_WAKE_MARKER for b in blocks
        )
        content = _blocks_to_user_content(blocks)

        async with slot.lock:
            rt = slot.runtime
            if is_internal_wake:
                # Zero-token short-circuit: a stale/duplicate wake with
                # nothing pending must not spend a model turn. Real wakes
                # have pending kernel events (loop drains them next).
                peek = getattr(rt.kernel, "peek_events", None)
                try:
                    pending = peek() if callable(peek) else []
                except Exception:
                    pending = []
                if not pending and _no_reply_enabled():
                    self._emit_update(
                        sid,
                        {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "NO_REPLY"},
                        },
                    )
                    self._send_result(req_id, {"stopReason": "end_turn"})
                    return
            rt.messages.append({"role": "user", "content": content})
            abort = AbortSignal()
            slot.abort = abort
            view = _AcpTurnView(sid, self._emit_update)
            try:
                outcome = await run_interactive_turn(rt, view, abort_event=abort)
            except Exception as exc:
                logger.exception("ACP prompt turn failed for session %s", sid)
                self._send_error(req_id, -32000, str(exc))
                return
            finally:
                slot.abort = None

            if outcome.status == TurnStatus.ERROR:
                err_msg = str(outcome.error) if outcome.error else "Turn failed"
                self._send_error(req_id, -32000, err_msg)
                return
            stop_reason = "cancelled" if outcome.status in (TurnStatus.ABORTED, TurnStatus.INTERRUPTED) else "end_turn"
            self._send_result(req_id, {"stopReason": stop_reason})

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for slot in list(self._sessions.values()):
            self._cancel_bg_watcher(slot)
            with contextlib.suppress(Exception):
                slot.runtime.kernel.close()
        self._sessions.clear()

    async def serve_stdio(self) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
        protocol = asyncio.StreamReaderProtocol(reader)
        await loop.connect_read_pipe(lambda: protocol, sys.stdin)
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    await self.handle_message(msg)
        finally:
            await self.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quartz acp-serve",
        description="Run Quartz as a stdio JSON-RPC 2.0 ACP coding-agent worker.",
    )
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="Default working directory.")
    parser.add_argument("--provider", default=None, help="LLM provider override.")
    parser.add_argument("--model", default=None, help="Model override.")
    parser.add_argument("--effort", default=None, help="Reasoning effort override.")
    return parser


def _handle_acp_serve_cli(argv: list[str]) -> None:
    from quartz.logging_config import configure_logging
    from quartz.mcp.pool import close_shared_host_mcp_pool
    from quartz.providers.http_pool import close_shared_async_http_clients

    args = _build_parser().parse_args(argv)
    configure_logging()
    server = AcpServer(
        default_cwd=args.cwd,
        provider=args.provider,
        model=args.model,
        effort=args.effort,
    )

    async def _run() -> None:
        try:
            await server.serve_stdio()
        finally:
            with contextlib.suppress(Exception):
                await close_shared_async_http_clients()

    try:
        asyncio.run(_run())
    finally:
        with contextlib.suppress(Exception):
            close_shared_host_mcp_pool()
