"""AgentMail transport adapter (WebSocket push + REST catch-up, reply, attachments)."""

from __future__ import annotations

import asyncio
import base64
import html
import logging
import os
import re
import stat
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from email.utils import parseaddr
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx2

from quartz.channels.format import sanitize_filename as _sanitize_filename
from quartz.channels.format import strip_html as _strip_html
from quartz.channels.types import (
    InboundAttachment,
    InboundMessage,
    MessageHandler,
    OutboundAttachment,
    OutboundMessage,
    OutboundReply,
    OutboundSent,
)
from quartz.channels.ws_client import AsyncWebSocketClient, WebSocketError

__all__ = [
    "DEFAULT_API_BASE",
    "DEFAULT_WS_URL",
    "MAX_CATCHUP_PAGES",
    "MAX_INBOUND_ATTACHMENT_BYTES",
    "MAX_INLINE_ATTACHMENT_BYTES",
    "AgentMailAdapter",
    "load_api_key",
    "parse_agentmail_message",
]

logger = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://api.agentmail.to/v0"
DEFAULT_WS_URL = "wss://ws.agentmail.to/v0"
MAX_INLINE_ATTACHMENT_BYTES = 5 * 1024 * 1024
MAX_INBOUND_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_CATCHUP_PAGES = 10
DEFAULT_API_KEY_FILE = Path.home() / ".quartz" / "channels" / "agentmail.key"
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


def _get_first(data: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def _extract_sender(raw: Mapping[str, Any]) -> tuple[str, str | None]:
    raw_from = _get_first(raw, "from_", "from", "sender", default="")
    if isinstance(raw_from, list):
        raw_from = raw_from[0] if raw_from else ""
    if isinstance(raw_from, Mapping):
        addr = str(_get_first(raw_from, "email", "address", default="")).strip().lower()
        name = _get_first(raw_from, "name")
        return addr, str(name).strip() if name else None
    name, addr = parseaddr(str(raw_from))
    return addr.strip().lower(), name.strip() or None


def _extract_attachments(raw: Mapping[str, Any]) -> tuple[InboundAttachment, ...]:
    raw_atts = raw.get("attachments")
    if not isinstance(raw_atts, list):
        return ()
    items: list[InboundAttachment] = []
    for att in raw_atts:
        if not isinstance(att, Mapping):
            continue
        att_id = str(_get_first(att, "attachment_id", "attachmentId", "id", default=""))
        filename = str(_get_first(att, "filename", "name", default="attachment"))
        content_type = str(_get_first(att, "content_type", "contentType", "mime_type", default="application/octet-stream"))
        raw_size = att.get("size")
        size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) else None
        download_url = _get_first(att, "download_url", "downloadUrl")
        items.append(
            InboundAttachment(
                attachment_id=att_id,
                filename=filename,
                content_type=content_type,
                size=size,
                download_url=str(download_url) if download_url else None,
            )
        )
    return tuple(items)


def _extract_headers(raw: Mapping[str, Any]) -> dict[str, str]:
    raw_headers = raw.get("headers")
    if not isinstance(raw_headers, Mapping):
        return {}
    return {str(k).lower(): str(v) for k, v in raw_headers.items()}


def _read_key_file(path: Path) -> str:
    if os.name == "posix":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            logger.warning(
                "AgentMail API key file %s has overly permissive mode %o; run: chmod 600 %s",
                path,
                mode,
                path,
            )
    return path.read_text(encoding="utf-8").strip()


def load_api_key(api_key: str | None = None, api_key_file: Path | None = None) -> str:
    """Resolve the AgentMail API key from argument, key file, or environment."""
    if api_key and api_key.strip():
        return api_key.strip()

    key_path = api_key_file if api_key_file is not None else DEFAULT_API_KEY_FILE
    if key_path.is_file():
        value = _read_key_file(key_path)
        if value:
            return value

    env_key = os.getenv("AGENTMAIL_API_KEY", "").strip()
    if env_key:
        return env_key

    raise ValueError(
        "AgentMail API key not found. Provide it via --api-key-file "
        f"(default {DEFAULT_API_KEY_FILE}, recommended chmod 600) or the AGENTMAIL_API_KEY environment variable."
    )


def parse_agentmail_message(raw: Mapping[str, Any], *, channel: str = "email") -> InboundMessage:
    """Normalize an AgentMail message payload (REST or WebSocket) into an InboundMessage."""
    thread_id = str(_get_first(raw, "thread_id", "threadId", default=""))
    message_id = str(_get_first(raw, "message_id", "messageId", "id", default=""))
    sender, sender_name = _extract_sender(raw)
    subject = str(raw.get("subject") or "")
    raw_text = str(raw.get("text") or "")
    extracted = str(_get_first(raw, "extracted_text", "extractedText", default=""))
    text = extracted if extracted.strip() else raw_text
    if not text.strip():
        raw_html = str(_get_first(raw, "extracted_html", "extractedHtml", "html", default=""))
        if raw_html.strip():
            text = _strip_html(raw_html)
    timestamp = str(_get_first(raw, "timestamp", "created_at", "createdAt", "date", default=""))

    raw_labels = raw.get("labels")
    labels = tuple(str(label) for label in raw_labels) if isinstance(raw_labels, list) else ()
    lower_labels = {label.lower() for label in labels}

    return InboundMessage(
        channel=channel,
        thread_id=thread_id,
        message_id=message_id,
        sender=sender,
        sender_name=sender_name,
        subject=subject,
        text=text,
        raw_text=raw_text,
        timestamp=timestamp,
        labels=labels,
        headers=_extract_headers(raw),
        attachments=_extract_attachments(raw),
        is_authenticated="unauthenticated" not in lower_labels,
        is_spam="spam" in lower_labels,
    )


def _is_pure_sent(raw: Mapping[str, Any]) -> bool:
    raw_labels = raw.get("labels")
    if not isinstance(raw_labels, list):
        return False
    lower = {str(label).lower() for label in raw_labels}
    return "sent" in lower and "received" not in lower


def _read_attachment_with_note(att: OutboundAttachment) -> tuple[bytes | None, str | None]:
    safe_name = _sanitize_filename(att.filename)
    if not att.path.is_file():
        logger.warning("Skipping missing outbound attachment: %s", att.path)
        return None, f"[Note: Skipped missing attachment '{safe_name}'.]"
    size = att.path.stat().st_size
    if size > MAX_INLINE_ATTACHMENT_BYTES:
        logger.warning(
            "Skipping outbound attachment %s (%d bytes exceeds %d byte inline limit)",
            att.path,
            size,
            MAX_INLINE_ATTACHMENT_BYTES,
        )
        return None, f"[Note: Skipped attachment '{safe_name}' (exceeds 5 MB inline limit).]"
    return att.path.read_bytes(), None


def _try_write_exclusive(
    dest_dir: Path,
    resolved_dir: Path,
    candidate_name: str,
    safe_name: str,
    data: bytes,
) -> Path | None:
    candidate = dest_dir / candidate_name
    if resolved_dir not in candidate.resolve().parents:
        raise ValueError(f"Refusing to write attachment outside {dest_dir}: {safe_name!r}")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(candidate, flags, 0o600)
    except FileExistsError:
        return None
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except Exception:
        with suppress(OSError):
            candidate.unlink()
        raise
    return candidate


def _write_unique_bytes(dest_dir: Path, safe_name: str, attachment_id: str, data: bytes) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dir = dest_dir.resolve()
    p = Path(safe_name)
    stem, suffix = p.stem, p.suffix
    short_id = re.sub(r"[^A-Za-z0-9_-]", "", attachment_id)[:12]
    initial = [safe_name]
    if short_id:
        initial.append(f"{stem}_{short_id}{suffix}")
    for name in initial:
        written = _try_write_exclusive(dest_dir, resolved_dir, name, safe_name, data)
        if written is not None:
            return written
    n = 1
    while True:
        written = _try_write_exclusive(dest_dir, resolved_dir, f"{stem}_{n}{suffix}", safe_name, data)
        if written is not None:
            return written
        n += 1


def _has_inline_body(item: Mapping[str, Any]) -> bool:
    for key in ("text", "extracted_text", "extractedText", "html", "extracted_html", "extractedHtml"):
        val = item.get(key)
        if val is not None and str(val).strip():
            return True
    return False


def _extract_message_list(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, Mapping):
        for key in ("messages", "items"):
            candidate = data.get(key)
            if isinstance(candidate, list):
                return [item for item in candidate if isinstance(item, dict)]
    return []


def _is_message_received_event(event: Mapping[str, Any]) -> bool:
    event_type = str(event.get("type") or "")
    sub_type = str(_get_first(event, "event_type", "eventType", default=""))
    return event_type in {"message_received", "message.received"} or sub_type == "message.received"


def _apply_skipped_notes(
    text: str,
    html_body: str | None,
    skipped_notes: list[str],
    *,
    has_attachments: bool,
) -> tuple[str, str | None]:
    if skipped_notes:
        note_block = "\n".join(skipped_notes)
        text = f"{text}\n\n{note_block}" if text else note_block
        if html_body is not None:
            escaped = "<br>".join(html.escape(note) for note in skipped_notes)
            html_body = f"{html_body}<p>{escaped}</p>"
    if not text.strip() and has_attachments:
        text = "(See attached file(s).)"
    return text, html_body


class AgentMailAdapter:
    """ChannelAdapter implementation backed by AgentMail WebSocket push + REST API."""

    def __init__(
        self,
        *,
        inbox_id: str,
        api_key: str,
        api_base: str = DEFAULT_API_BASE,
        ws_url: str = DEFAULT_WS_URL,
        http_client: httpx2.AsyncClient | None = None,
        ws_connect: Callable[..., Awaitable[Any]] | None = None,
        reconnect_base_s: float = 1.0,
        reconnect_max_s: float = 60.0,
        is_known: Callable[[str], bool] | None = None,
        send_retry_attempts: int = 3,
        send_retry_base_s: float = 0.5,
        max_inbound_attachment_bytes: int = MAX_INBOUND_ATTACHMENT_BYTES,
    ) -> None:
        self.inbox_id = inbox_id.strip()
        self._api_key = api_key
        self._api_base = api_base.rstrip("/")
        self._ws_url = ws_url
        self._owns_client = http_client is None
        self._client = http_client or httpx2.AsyncClient(timeout=30.0)
        self._ws_connect = ws_connect or AsyncWebSocketClient.connect
        self._reconnect_base_s = reconnect_base_s
        self._reconnect_max_s = reconnect_max_s
        self._is_known = is_known
        self._send_retry_attempts = max(1, send_retry_attempts)
        self._send_retry_base_s = send_retry_base_s
        self._max_inbound_attachment_bytes = max_inbound_attachment_bytes
        self._closed = False
        self._active_ws: Any = None

    def set_known_check(self, fn: Callable[[str], bool] | None) -> None:
        """Register a fast predicate returning True for already-processed message IDs."""
        self._is_known = fn

    @property
    def name(self) -> str:
        return "email"

    @property
    def self_address(self) -> str:
        return self.inbox_id.lower()

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"}

    def _quoted_inbox(self) -> str:
        return quote(self.inbox_id, safe="")

    async def _fetch_full_message(self, message_id: str) -> dict[str, Any] | None:
        url = f"{self._api_base}/inboxes/{self._quoted_inbox()}/messages/{quote(message_id, safe='')}"
        resp = await self._client.get(url, headers=self._auth_headers())
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else None

    async def _hydrate_message(self, item: dict[str, Any]) -> dict[str, Any]:
        if _has_inline_body(item):
            return item
        msg_id = str(_get_first(item, "message_id", "messageId", "id", default=""))
        if not msg_id:
            return item
        try:
            full = await self._fetch_full_message(msg_id)
        except httpx2.HTTPError as exc:
            logger.warning("Failed to fetch full AgentMail message %s: %s", msg_id, exc)
            return item
        return full if full is not None else item

    async def _fetch_catchup_page(self, page_token: str | None) -> tuple[list[dict[str, Any]], str | None]:
        url = f"{self._api_base}/inboxes/{self._quoted_inbox()}/messages"
        params: dict[str, Any] = {"limit": 50}
        if page_token:
            params["page_token"] = page_token
        resp = await self._client.get(url, params=params, headers=self._auth_headers())
        resp.raise_for_status()
        data = resp.json()
        next_token = _get_first(data, "next_page_token", "nextPageToken") if isinstance(data, Mapping) else None
        return _extract_message_list(data), str(next_token) if next_token else None

    async def catch_up(self, on_message: MessageHandler, *, hydrate: bool = True) -> int:
        candidates: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        page_token: str | None = None

        for _ in range(MAX_CATCHUP_PAGES):
            page_items, next_token = await self._fetch_catchup_page(page_token)
            page_ids = [
                str(_get_first(item, "message_id", "messageId", "id", default=""))
                for item in page_items
                if not _is_pure_sent(item)
            ]
            non_empty_ids = [mid for mid in page_ids if mid and mid not in seen_ids]
            known_ids: set[str] = set()
            if non_empty_ids and self._is_known is not None:
                is_known = self._is_known
                known_ids = await asyncio.to_thread(
                    lambda ids, check=is_known: {mid for mid in ids if check(mid)},
                    non_empty_ids,
                )
            saw_unknown = False
            for item in page_items:
                if _is_pure_sent(item):
                    continue
                msg_id = str(_get_first(item, "message_id", "messageId", "id", default=""))
                if msg_id:
                    if msg_id in seen_ids or msg_id in known_ids:
                        continue
                    seen_ids.add(msg_id)
                saw_unknown = True
                candidates.append(item)
            if not next_token or (page_items and non_empty_ids and not saw_unknown):
                break
            page_token = next_token

        candidates.sort(
            key=lambda m: str(_get_first(m, "timestamp", "created_at", "createdAt", "date", default=""))
        )

        count = 0
        for item in candidates:
            hydrated = await self._hydrate_message(item) if hydrate else item
            msg = parse_agentmail_message(hydrated, channel=self.name)
            await on_message(msg)
            count += 1
        return count

    async def _consume_ws_events(self, ws: Any, on_message: MessageHandler) -> None:
        while not self._closed:
            event = await ws.recv_json()
            if not isinstance(event, Mapping):
                continue
            event_type = str(event.get("type") or "")
            if event_type == "ping":
                await ws.send_json({"type": "pong"})
                continue
            if event_type == "error":
                logger.warning("AgentMail WebSocket server error event: %s", event)
                continue
            if event_type == "subscribed":
                logger.info("AgentMail WebSocket subscribed to %s", self.inbox_id)
                continue
            if event_type == "pong":
                continue
            if not _is_message_received_event(event):
                continue
            payload = event.get("message")
            raw_msg = dict(payload) if isinstance(payload, Mapping) else dict(event)
            if not _has_inline_body(raw_msg):
                raw_msg = await self._hydrate_message(raw_msg)
            await on_message(parse_agentmail_message(raw_msg, channel=self.name))

    async def _close_active_ws(self) -> None:
        ws = self._active_ws
        self._active_ws = None
        if ws is None:
            return
        with suppress(Exception):
            await ws.close()

    async def start(self, on_message: MessageHandler) -> None:
        backoff = self._reconnect_base_s
        connected_once = False

        while not self._closed:
            try:
                ws = await self._ws_connect(self._ws_url, headers=self._auth_headers())
                self._active_ws = ws
                await ws.send_json({"type": "subscribe", "inbox_ids": [self.inbox_id]})
                backoff = self._reconnect_base_s
                if connected_once:
                    await self.catch_up(on_message)
                connected_once = True
                await self._consume_ws_events(ws, on_message)
            except asyncio.CancelledError:
                raise
            except (WebSocketError, OSError, httpx2.HTTPError, ValueError) as exc:
                if self._closed:
                    return
                logger.warning("AgentMail WebSocket disconnected (%s); reconnecting in %.1fs", exc, backoff)
            finally:
                await self._close_active_ws()

            if self._closed:
                return
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self._reconnect_max_s)

    async def _encode_attachments(
        self,
        attachments: tuple[OutboundAttachment, ...],
    ) -> tuple[list[dict[str, str]], list[str]]:
        encoded: list[dict[str, str]] = []
        skipped_notes: list[str] = []
        for att in attachments:
            data, note = await asyncio.to_thread(_read_attachment_with_note, att)
            if note is not None:
                skipped_notes.append(note)
            if data is None:
                continue
            encoded.append(
                {
                    "filename": _sanitize_filename(att.filename),
                    "content": base64.b64encode(data).decode("ascii"),
                    "content_type": att.content_type,
                }
            )
        return encoded, skipped_notes

    async def _post_with_retry(self, url: str, json_body: dict[str, Any]) -> httpx2.Response:
        last_attempt = self._send_retry_attempts - 1
        for attempt in range(self._send_retry_attempts):
            try:
                resp = await self._client.post(url, json=json_body, headers=self._auth_headers())
            except httpx2.TransportError as exc:
                if attempt >= last_attempt:
                    raise
                delay = self._send_retry_base_s * (2**attempt)
                logger.warning("AgentMail send transport error (%s); retrying in %.2fs", exc, delay)
                await asyncio.sleep(delay)
                continue
            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < last_attempt:
                delay = self._send_retry_base_s * (2**attempt)
                logger.warning("AgentMail send returned HTTP %d; retrying in %.2fs", resp.status_code, delay)
                await asyncio.sleep(delay)
                continue
            resp.raise_for_status()
            return resp
        raise RuntimeError("unreachable retry loop termination")

    async def send_reply(self, reply: OutboundReply) -> str | None:
        encoded_atts, skipped_notes = await self._encode_attachments(reply.attachments)
        text, html_body = _apply_skipped_notes(
            reply.text,
            reply.html,
            skipped_notes,
            has_attachments=bool(encoded_atts),
        )

        body: dict[str, Any]
        if reply.in_reply_to:
            url = f"{self._api_base}/inboxes/{self._quoted_inbox()}/messages/{quote(reply.in_reply_to, safe='')}/reply"
            body = {"text": text}
            if reply.recipient:
                body["to"] = [reply.recipient]
        else:
            url = f"{self._api_base}/inboxes/{self._quoted_inbox()}/messages/send"
            body = {
                "to": reply.recipient,
                "subject": reply.subject or "Quartz update",
                "text": text,
            }
        if html_body is not None:
            body["html"] = html_body
        if encoded_atts:
            body["attachments"] = encoded_atts

        resp = await self._post_with_retry(url, body)
        data = resp.json()
        if isinstance(data, Mapping):
            msg_id = _get_first(data, "message_id", "messageId", "id")
            return str(msg_id) if msg_id else None
        return None

    async def send_new_thread(self, message: OutboundMessage) -> OutboundSent:
        """Send a proactive outbound message starting a new AgentMail thread."""
        recipient = message.recipient.strip()
        if not recipient:
            raise ValueError("Cannot send AgentMail message without a recipient email address")
        encoded_atts, skipped_notes = await self._encode_attachments(message.attachments)
        text, html_body = _apply_skipped_notes(
            message.text,
            message.html,
            skipped_notes,
            has_attachments=bool(encoded_atts),
        )

        url = f"{self._api_base}/inboxes/{self._quoted_inbox()}/messages/send"
        body: dict[str, Any] = {
            "to": [recipient],
            "subject": message.subject.strip() or "Quartz update",
            "text": text,
        }
        if html_body is not None:
            body["html"] = html_body
        if encoded_atts:
            body["attachments"] = encoded_atts

        resp = await self._post_with_retry(url, body)
        data = resp.json()
        if not isinstance(data, Mapping):
            raise RuntimeError("Invalid AgentMail send response: expected JSON object")
        raw_msg_id = _get_first(data, "message_id", "messageId", "id")
        raw_thread_id = _get_first(data, "thread_id", "threadId")
        message_id = str(raw_msg_id) if raw_msg_id else None
        thread_id = str(raw_thread_id) if raw_thread_id else message_id
        if not thread_id:
            raise RuntimeError("AgentMail send response missing thread_id and message_id")
        return OutboundSent(thread_id=thread_id, message_id=message_id)

    async def mark_processed(self, message: InboundMessage) -> None:
        url = f"{self._api_base}/inboxes/{self._quoted_inbox()}/messages/{quote(message.message_id, safe='')}"
        try:
            resp = await self._client.patch(
                url,
                json={"remove_labels": ["unread"]},
                headers=self._auth_headers(),
            )
            resp.raise_for_status()
        except httpx2.HTTPError as exc:
            logger.debug("Failed to mark AgentMail message %s as processed: %s", message.message_id, exc)

    async def _read_bounded_bytes(self, resp: httpx2.Response, label: str) -> bytes | None:
        raw_cl = resp.headers.get("content-length", "").strip()
        if raw_cl.isdigit() and int(raw_cl) > self._max_inbound_attachment_bytes:
            logger.warning(
                "Skipping oversized inbound attachment %s (Content-Length %s exceeds %d bytes)",
                label,
                raw_cl,
                self._max_inbound_attachment_bytes,
            )
            return None
        chunks: list[bytes] = []
        total = 0
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > self._max_inbound_attachment_bytes:
                logger.warning(
                    "Skipping oversized inbound attachment %s (exceeds %d bytes)",
                    label,
                    self._max_inbound_attachment_bytes,
                )
                return None
            chunks.append(chunk)
        return b"".join(chunks)

    async def _fetch_url_bounded(self, url: str, label: str, *, headers: dict[str, str] | None = None) -> bytes | None:
        async with self._client.stream("GET", url, headers=headers) as resp:
            resp.raise_for_status()
            return await self._read_bounded_bytes(resp, label)

    async def _fetch_attachment_bytes(self, message: InboundMessage, attachment: InboundAttachment) -> bytes | None:
        label = attachment.filename or attachment.attachment_id
        if attachment.download_url and urlsplit(attachment.download_url).scheme.lower() == "https":
            return await self._fetch_url_bounded(attachment.download_url, label)

        url = (
            f"{self._api_base}/inboxes/{self._quoted_inbox()}"
            f"/messages/{quote(message.message_id, safe='')}"
            f"/attachments/{quote(attachment.attachment_id, safe='')}"
        )
        async with self._client.stream("GET", url, headers=self._auth_headers()) as resp:
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "").lower()
            if "application/json" not in content_type:
                return await self._read_bounded_bytes(resp, label)
            await resp.aread()
            data = resp.json()

        if not isinstance(data, Mapping):
            return None
        redirect_url = _get_first(data, "download_url", "downloadUrl")
        if not redirect_url or urlsplit(str(redirect_url)).scheme.lower() != "https":
            return None
        return await self._fetch_url_bounded(str(redirect_url), label)

    async def download_attachment(
        self,
        message: InboundMessage,
        attachment: InboundAttachment,
        dest_dir: Path,
    ) -> Path | None:
        safe_name = _sanitize_filename(attachment.filename)
        try:
            data = await self._fetch_attachment_bytes(message, attachment)
        except httpx2.HTTPError as exc:
            logger.warning("Failed to download attachment %s: %s", safe_name, exc)
            return None
        if data is None:
            return None
        return await asyncio.to_thread(_write_unique_bytes, dest_dir, safe_name, attachment.attachment_id, data)

    async def close(self) -> None:
        self._closed = True
        await self._close_active_ws()
        if self._owns_client:
            await self._client.aclose()
