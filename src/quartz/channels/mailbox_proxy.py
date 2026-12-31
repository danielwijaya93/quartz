"""Mailbox proxy: split JMAP transport (service account) from agent worker.

The proxy server runs the real :class:`~quartz.channels.jmap.JmapAdapter`
under a dedicated OS/service account that alone can read the mailbox
credential file. The agent worker (possibly a different OS user) talks to
it over a Unix socket speaking length-prefixed JSON-RPC. The server checks
the peer UID via ``SO_PEERCRED`` before serving any request, pushes inbound
messages to the subscribed client during ``start``/``catch_up``, and calls
back into the client for the known-message filter callables the gateway
registers (those run in ``asyncio.to_thread`` on the server side, so the
bridge blocks a thread on a ``run_coroutine_threadsafe`` future).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import itertools
import json
import logging
import os
import socket
import struct
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .jmap import JmapSession
from .types import (
    InboundAttachment,
    InboundMessage,
    MessageHandler,
    OutboundAttachment,
    OutboundMessage,
    OutboundReply,
    OutboundSent,
)

logger = logging.getLogger(__name__)

__all__ = [
    "ProxyMailboxAdapter",
    "peer_uid",
]

_HEADER = struct.Struct("!Q")
_MAX_FRAME_BYTES = 64 * 1024 * 1024
_SO_PEERCRED = 17  # Linux
_Ucred = struct.Struct("3i")


def peer_uid(sock: Any) -> int | None:
    """Return the UID of the process on the other end of a Unix socket."""
    if sock is None:
        return None
    try:
        if sys.platform == "darwin":
            # Darwin xucred: SOL_LOCAL (0) / LOCAL_PEERCRED, uid at offset 4 of 76-byte struct.
            raw = sock.getsockopt(0, getattr(socket, "LOCAL_PEERCRED", 1), 80)
            if len(raw) < 8:
                return None
            return int(struct.unpack_from("I", raw, 4)[0])
        raw = sock.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, _Ucred.size)
    except AttributeError, OSError:
        return None
    if len(raw) < _Ucred.size:
        return None
    _pid, uid, _gid = _Ucred.unpack(raw[: _Ucred.size])
    return int(uid)


# --------------------------------------------------------------------------
# Serialization helpers
# --------------------------------------------------------------------------


def _inbound_to_dict(msg: InboundMessage) -> dict[str, Any]:
    return {
        "channel": msg.channel,
        "thread_id": msg.thread_id,
        "message_id": msg.message_id,
        "sender": msg.sender,
        "sender_name": msg.sender_name,
        "subject": msg.subject,
        "text": msg.text,
        "raw_text": msg.raw_text,
        "timestamp": msg.timestamp,
        "labels": list(msg.labels),
        "headers": dict(msg.headers),
        "attachments": [dataclasses.asdict(a) for a in msg.attachments],
        "is_authenticated": msg.is_authenticated,
        "is_spam": msg.is_spam,
    }


def _inbound_from_dict(data: Mapping[str, Any]) -> InboundMessage:
    return InboundMessage(
        channel=str(data.get("channel") or ""),
        thread_id=str(data.get("thread_id") or ""),
        message_id=str(data.get("message_id") or ""),
        sender=str(data.get("sender") or ""),
        sender_name=data.get("sender_name"),  # type: ignore[arg-type]
        subject=str(data.get("subject") or ""),
        text=str(data.get("text") or ""),
        raw_text=str(data.get("raw_text") or ""),
        timestamp=str(data.get("timestamp") or ""),
        labels=tuple(str(x) for x in (data.get("labels") or [])),
        headers={str(k): str(v) for k, v in (data.get("headers") or {}).items()},
        attachments=tuple(
            InboundAttachment(
                attachment_id=str(a.get("attachment_id") or ""),
                filename=str(a.get("filename") or ""),
                content_type=str(a.get("content_type") or "application/octet-stream"),
                size=a.get("size"),  # type: ignore[arg-type]
            )
            for a in (data.get("attachments") or [])
            if isinstance(a, Mapping)
        ),
        is_authenticated=bool(data.get("is_authenticated")),
        is_spam=bool(data.get("is_spam")),
    )


def _attachment_to_dict(att: OutboundAttachment, data: bytes) -> dict[str, Any]:
    return {
        "filename": att.filename,
        "content_type": att.content_type,
        "data_b64": base64.b64encode(data).decode("ascii"),
    }


def _session_to_dict(session: JmapSession) -> dict[str, Any]:
    return {
        "account_id": session.account_id,
        "api_url": session.api_url,
        "upload_url": session.upload_url,
        "download_url": session.download_url,
        "event_source_url": session.event_source_url,
        "capabilities": sorted(session.capabilities),
        "mailboxes_by_role": dict(session.mailboxes_by_role),
        "junk_mailbox_ids": sorted(session.junk_mailbox_ids),
        "identity_id": session.identity_id,
        "identity_email": session.identity_email,
    }


def _session_from_dict(data: Mapping[str, Any]) -> JmapSession:
    return JmapSession(
        account_id=str(data.get("account_id") or ""),
        api_url=str(data.get("api_url") or ""),
        upload_url=str(data.get("upload_url") or ""),
        download_url=str(data.get("download_url") or ""),
        event_source_url=str(data.get("event_source_url") or ""),
        capabilities=frozenset(str(x) for x in (data.get("capabilities") or [])),
        mailboxes_by_role={str(k): str(v) for k, v in (data.get("mailboxes_by_role") or {}).items()},
        junk_mailbox_ids=frozenset(str(x) for x in (data.get("junk_mailbox_ids") or [])),
        identity_id=data.get("identity_id"),  # type: ignore[arg-type]
        identity_email=data.get("identity_email"),  # type: ignore[arg-type]
    )


# --------------------------------------------------------------------------
# Framed RPC connection
# --------------------------------------------------------------------------


class _RpcConnection:
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        on_request: Callable[[str, dict[str, Any]], Any] | None = None,
        on_event: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._on_request = on_request
        self._on_event = on_event
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._ids = itertools.count(1)
        self._id_lock = threading.Lock()
        self._send_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._event_task: asyncio.Task[Any] | None = None
        self.closed = False

    async def _write(self, obj: Mapping[str, Any]) -> None:
        payload = json.dumps(obj).encode("utf-8")
        if len(payload) > _MAX_FRAME_BYTES:
            raise ValueError("mailbox proxy frame too large")
        frame = _HEADER.pack(len(payload)) + payload
        async with self._send_lock:
            self._writer.write(frame)
            await self._writer.drain()

    async def _read_frame(self) -> dict[str, Any] | None:
        try:
            header = await self._reader.readexactly(_HEADER.size)
        except asyncio.IncompleteReadError, ConnectionError:
            return None
        (size,) = _HEADER.unpack(header)
        if size < 0 or size > _MAX_FRAME_BYTES:
            raise ConnectionError(f"mailbox proxy frame too large: {size}")
        try:
            payload = await self._reader.readexactly(size)
        except asyncio.IncompleteReadError, ConnectionError:
            return None
        obj = json.loads(payload.decode("utf-8"))
        return obj if isinstance(obj, dict) else None

    async def call(self, method: str, args: dict[str, Any] | None = None, *, timeout: float | None = None) -> Any:
        if self.closed:
            raise ConnectionError("mailbox proxy connection is closed")
        with self._id_lock:
            req_id = next(self._ids)
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await self._write({"type": "request", "id": req_id, "method": method, "args": args or {}})
            if timeout is not None:
                return await asyncio.wait_for(fut, timeout)
            return await fut
        finally:
            self._pending.pop(req_id, None)

    async def send_event(self, payload: Mapping[str, Any]) -> None:
        if self.closed:
            raise ConnectionError("mailbox proxy connection is closed")
        await self._write({"type": "event", **dict(payload)})

    async def _run_events(self) -> None:
        while True:
            obj = await self._event_queue.get()
            try:
                if self._on_event is not None:
                    result = self._on_event(obj)
                    if asyncio.iscoroutine(result):
                        await result
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("mailbox proxy event handler failed")
            finally:
                self._event_queue.task_done()

    async def drain_events(self) -> None:
        """Wait until all events queued so far have finished executing."""
        if self._event_task is not None and not self._event_task.done():
            await self._event_queue.join()

    async def run(self) -> None:
        if self._on_event is not None and self._event_task is None:
            self._event_task = asyncio.create_task(self._run_events())
        try:
            while not self.closed:
                obj = await self._read_frame()
                if obj is None:
                    break
                kind = obj.get("type")
                if kind == "response":
                    req_id = obj.get("id")
                    fut = self._pending.pop(req_id, None) if isinstance(req_id, int) else None
                    if fut is None or fut.done():
                        continue
                    if obj.get("error"):
                        fut.set_exception(RuntimeError(str(obj["error"])))
                    else:
                        fut.set_result(obj.get("result"))
                elif kind == "request":
                    task = asyncio.create_task(self._dispatch(obj))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
                elif kind == "event" and self._on_event is not None:
                    self._event_queue.put_nowait(obj)
                # unknown frames are ignored
        finally:
            self.close()

    async def _dispatch(self, obj: Mapping[str, Any]) -> None:
        req_id = obj.get("id")
        method = str(obj.get("method") or "")
        args = obj.get("args") if isinstance(obj.get("args"), dict) else {}
        try:
            if self._on_request is None:
                raise RuntimeError("no request handler on this connection")
            result = self._on_request(method, args or {})
            if asyncio.iscoroutine(result):
                result = await result
            await self._write({"type": "response", "id": req_id, "result": result})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            with contextlib.suppress(Exception):
                await self._write({"type": "response", "id": req_id, "error": f"{type(exc).__name__}: {exc}"})

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError("mailbox proxy connection closed"))
        self._pending.clear()
        for task in list(self._tasks):
            task.cancel()
        if self._event_task is not None and not self._event_task.done():
            self._event_task.cancel()
        with contextlib.suppress(Exception):
            self._writer.close()


def _run_reverse_call(
    conn: _RpcConnection, method: str, args: dict[str, Any], loop: asyncio.AbstractEventLoop, timeout: float = 30.0
) -> Any:
    """Block the calling (worker) thread until the peer answers a reverse RPC."""
    fut = asyncio.run_coroutine_threadsafe(conn.call(method, args), loop)
    return fut.result(timeout=timeout)


def _install_filter_bridges(
    adapter: Any,
    conn: _RpcConnection,
    *,
    has_known: bool,
    has_unknown: bool,
) -> tuple[Any, Any]:
    """Point the adapter's filter callables at reverse RPCs; return previous values to restore."""
    loop = asyncio.get_running_loop()
    prev_known = getattr(adapter, "_is_known", None)
    prev_unknown = getattr(adapter, "_filter_unknown", None)
    set_known = getattr(adapter, "set_known_check", None)
    set_unknown = getattr(adapter, "set_unknown_filter", None)
    if callable(set_known):
        if has_known:

            def _known(mid: str) -> bool:
                return bool(_run_reverse_call(conn, "filter_known", {"id": str(mid)}, loop))

            set_known(_known)
        else:
            set_known(None)
    if callable(set_unknown):
        if has_unknown:

            def _unknown(ids: Sequence[str]) -> list[str]:
                result = _run_reverse_call(conn, "filter_unknown", {"ids": [str(x) for x in ids]}, loop)
                return [str(x) for x in result] if isinstance(result, list) else []

            set_unknown(_unknown)
        else:
            set_unknown(None)
    return prev_known, prev_unknown


def _restore_filter_bridges(adapter: Any, prev_known: Any, prev_unknown: Any) -> None:
    set_known = getattr(adapter, "set_known_check", None)
    set_unknown = getattr(adapter, "set_unknown_filter", None)
    if callable(set_known):
        with contextlib.suppress(Exception):
            set_known(prev_known)
    if callable(set_unknown):
        with contextlib.suppress(Exception):
            set_unknown(prev_unknown)


def _materialize_attachments(items: Any, tmpdir: Path) -> tuple[OutboundAttachment, ...]:
    out: list[OutboundAttachment] = []
    if not isinstance(items, list):
        return ()
    for idx, item in enumerate(items):
        if not isinstance(item, Mapping):
            continue
        filename = str(item.get("filename") or f"attachment-{idx}")
        safe = Path(filename).name or f"attachment-{idx}"
        data = base64.b64decode(str(item.get("data_b64") or ""))
        path = tmpdir / f"{idx}-{safe}"
        path.write_bytes(data)
        out.append(
            OutboundAttachment(
                path=path,
                filename=filename,
                content_type=str(item.get("content_type") or "application/octet-stream"),
            )
        )
    return tuple(out)


# --------------------------------------------------------------------------
# Client adapter (worker side)
# --------------------------------------------------------------------------


def _safe_dest_name(filename: str, attachment_id: str, dest_dir: Path) -> Path:
    from .format import sanitize_filename

    safe = sanitize_filename(filename)
    candidate = dest_dir / safe
    if not candidate.exists():
        return candidate
    stem = Path(safe).stem
    suffix = Path(safe).suffix
    short = "".join(ch for ch in attachment_id if ch.isalnum())[:12]
    for idx in range(100):
        trial = dest_dir / (f"{stem}_{short}{idx}{suffix}" if short else f"{stem}-{idx}{suffix}")
        if not trial.exists():
            return trial
    return dest_dir / f"{stem}-{os.getpid()}{suffix}"


class ProxyMailboxAdapter:
    """ChannelAdapter client speaking to a MailboxProxyServer over a Unix socket."""

    def __init__(
        self,
        socket_path: Path,
        *,
        name: str = "email",
        self_address: str = "",
        request_timeout: float = 120.0,
        reconnect: bool = False,
    ) -> None:
        self._socket_path = Path(socket_path)
        self._name = name
        self._self_address = self_address
        self._request_timeout = request_timeout
        self._reconnect = reconnect
        self._conn: _RpcConnection | None = None
        self._connect_lock = asyncio.Lock()
        self._reader_task: asyncio.Task[Any] | None = None
        self._handler: MessageHandler | None = None
        self._closed_event = asyncio.Event()
        self._closed_event.set()
        self._stopping = False
        self._is_known: Callable[[str], bool] | None = None
        self._filter_unknown: Callable[[Sequence[str]], list[str]] | None = None

    # -- filter registration (mirrors JmapAdapter setters) --
    def set_known_check(self, fn: Callable[[str], bool] | None) -> None:
        self._is_known = fn

    def set_unknown_filter(self, fn: Callable[[Sequence[str]], list[str]] | None) -> None:
        self._filter_unknown = fn

    @property
    def name(self) -> str:
        return self._name

    @property
    def self_address(self) -> str:
        return self._self_address

    async def _on_event(self, obj: Mapping[str, Any]) -> None:
        event = str(obj.get("event") or "")
        if event == "message":
            handler = self._handler
            if handler is None:
                return
            msg = _inbound_from_dict(obj.get("message") or {})
            try:
                await handler(msg)
            except Exception:
                logger.exception("mailbox proxy message handler failed")
        elif event == "closed":
            err = obj.get("error")
            if err:
                logger.warning("mailbox proxy stream closed with error: %s", err)
            self._closed_event.set()

    async def _ensure_connected(self) -> _RpcConnection:
        if self._conn is not None and not self._conn.closed:
            return self._conn
        async with self._connect_lock:
            if self._conn is not None and not self._conn.closed:
                return self._conn
            reader, writer = await asyncio.open_unix_connection(str(self._socket_path))
            conn = _RpcConnection(reader, writer, on_request=self._handle_reverse, on_event=self._on_event)
            self._conn = conn
            self._reader_task = asyncio.create_task(conn.run())
            self._reader_task.add_done_callback(lambda _t: self._closed_event.set())
            if not self._self_address:
                try:
                    info = await conn.call("info", {}, timeout=10.0)
                    if isinstance(info, Mapping):
                        if not self._name:
                            self._name = str(info.get("name") or "email")
                        self._self_address = str(info.get("self_address") or "")
                except Exception:
                    logger.debug("mailbox proxy info lookup failed", exc_info=True)
            return conn

    async def _handle_reverse(self, method: str, args: dict[str, Any]) -> Any:
        if method == "filter_known":
            mid = str(args.get("id") or "")
            if self._is_known is None:
                return False
            return bool(await asyncio.to_thread(self._is_known, mid))
        if method == "filter_unknown":
            ids = [str(x) for x in (args.get("ids") or [])]
            if self._filter_unknown is None:
                if self._is_known is None:
                    return ids
                is_known = self._is_known
                return await asyncio.to_thread(lambda: [mid for mid in ids if not is_known(mid)])
            filter_unknown = self._filter_unknown
            result = await asyncio.to_thread(filter_unknown, ids)
            return [str(x) for x in result]
        raise RuntimeError(f"unknown reverse mailbox proxy method: {method}")

    async def _call(self, method: str, args: dict[str, Any] | None = None) -> Any:
        conn = await self._ensure_connected()
        return await conn.call(method, args or {}, timeout=self._request_timeout)

    async def discover_session(self) -> JmapSession:
        data = await self._call("discover_session")
        return _session_from_dict(data or {})

    async def catch_up(self, on_message: MessageHandler) -> int:
        prev = self._handler
        self._handler = on_message
        try:
            conn = await self._ensure_connected()
            result = await conn.call(
                "catch_up",
                {"has_known": self._is_known is not None, "has_unknown": self._filter_unknown is not None},
                timeout=self._request_timeout,
            )
            await conn.drain_events()
            return int((result or {}).get("count") or 0)
        finally:
            self._handler = prev

    async def start(self, on_message: MessageHandler) -> None:
        self._handler = on_message
        self._stopping = False
        backoff = 1.0
        while not self._stopping:
            self._closed_event.clear()
            try:
                await self._call(
                    "start",
                    {"has_known": self._is_known is not None, "has_unknown": self._filter_unknown is not None},
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._stopping or not self._reconnect:
                    raise
                logger.warning("mailbox proxy start failed (%s); retrying in %.1fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 15.0)
                continue
            backoff = 1.0
            await self._closed_event.wait()
            if self._stopping or not self._reconnect:
                return
            logger.warning("mailbox proxy connection closed unexpectedly; reconnecting in %.1fs", backoff)
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2.0, 15.0)

    async def _serialize_attachments(self, attachments: tuple[OutboundAttachment, ...]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for att in attachments:
            data = await asyncio.to_thread(Path(att.path).read_bytes)
            out.append(_attachment_to_dict(att, data))
        return out

    async def send_reply(self, reply: OutboundReply) -> str | None:
        result = await self._call(
            "send_reply",
            {
                "thread_id": reply.thread_id,
                "in_reply_to": reply.in_reply_to,
                "text": reply.text,
                "html": reply.html,
                "subject": reply.subject,
                "recipient": reply.recipient,
                "attachments": await self._serialize_attachments(reply.attachments),
            },
        )
        return (result or {}).get("message_id")

    async def send_new_thread(self, message: OutboundMessage) -> OutboundSent:
        result = await self._call(
            "send_new_thread",
            {
                "recipient": message.recipient,
                "subject": message.subject,
                "text": message.text,
                "html": message.html,
                "attachments": await self._serialize_attachments(message.attachments),
            },
        )
        result = result or {}
        return OutboundSent(thread_id=str(result.get("thread_id") or ""), message_id=result.get("message_id"))

    async def set_keywords(self, message_id: str, keywords: Mapping[str, bool | None]) -> None:
        await self._call("set_keywords", {"message_id": message_id, "keywords": dict(keywords)})

    async def mark_processed(self, message: InboundMessage) -> None:
        await self._call("mark_processed", {"message": _inbound_to_dict(message)})

    async def download_attachment(
        self,
        message: InboundMessage,
        attachment: InboundAttachment,
        dest_dir: Path,
    ) -> Path | None:
        result = await self._call(
            "download_attachment",
            {"message": _inbound_to_dict(message), "attachment": dataclasses.asdict(attachment)},
        )
        if not result or result.get("path") is None:
            return None
        dest_dir = Path(dest_dir)
        await asyncio.to_thread(dest_dir.mkdir, parents=True, exist_ok=True)
        dest = _safe_dest_name(str(result.get("filename") or attachment.filename), attachment.attachment_id, dest_dir)
        data = base64.b64decode(str(result.get("data_b64") or ""))
        await asyncio.to_thread(dest.write_bytes, data)
        return dest

    async def close(self) -> None:
        self._stopping = True
        conn = self._conn
        self._conn = None
        self._closed_event.set()
        if conn is not None and not conn.closed:
            with contextlib.suppress(Exception):
                await conn.call("stop", {}, timeout=10.0)
            conn.close()
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader_task
            self._reader_task = None
