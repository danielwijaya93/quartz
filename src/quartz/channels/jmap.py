"""Stalwart / RFC 8620 & RFC 8621 JMAP transport adapter."""

from __future__ import annotations

import asyncio
import dataclasses
import html
import logging
import os
import random
import re
import stat
from collections import OrderedDict
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import httpx2

from quartz.channels.format import sanitize_filename, strip_html, strip_quoted_reply
from quartz.channels.types import (
    InboundAttachment,
    InboundMessage,
    MessageHandler,
    OutboundAttachment,
    OutboundMessage,
    OutboundReply,
    OutboundSent,
)

__all__ = [
    "DEFAULT_MAX_ATTACHMENT_BYTES",
    "DEFAULT_PASSWORD_FILE",
    "JMAP_CORE_CAPABILITY",
    "JMAP_MAIL_CAPABILITY",
    "JMAP_SUBMISSION_CAPABILITY",
    "MAX_CATCHUP_PAGES",
    "JmapAdapter",
    "JmapConfig",
    "JmapSession",
    "load_password",
    "parse_jmap_email",
]

logger = logging.getLogger(__name__)

JMAP_CORE_CAPABILITY = "urn:ietf:params:jmap:core"
JMAP_MAIL_CAPABILITY = "urn:ietf:params:jmap:mail"
JMAP_SUBMISSION_CAPABILITY = "urn:ietf:params:jmap:submission"

DEFAULT_MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_BODY_VALUE_BYTES = 1 * 1024 * 1024
DEFAULT_PASSWORD_FILE = Path.home() / ".quartz" / "channels" / "jmap.password"
MAX_CATCHUP_PAGES = 10
_MAX_THREAD_META_CACHE = 500
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_REPLY_PREFIX_RE = re.compile(r"^\s*re\s*:", re.IGNORECASE)

_EMAIL_GET_PROPERTIES = (
    "id",
    "blobId",
    "threadId",
    "mailboxIds",
    "keywords",
    "size",
    "receivedAt",
    "sentAt",
    "messageId",
    "inReplyTo",
    "references",
    "from",
    "replyTo",
    "to",
    "cc",
    "subject",
    "preview",
    "headers",
    "textBody",
    "htmlBody",
    "bodyValues",
    "attachments",
)

_PARENT_GET_PROPERTIES = (
    "id",
    "messageId",
    "references",
    "subject",
    "from",
    "replyTo",
)


@dataclasses.dataclass(frozen=True, slots=True)
class JmapConfig:
    """Configuration options for :class:`JmapAdapter`."""

    server_url: str
    username: str = ""
    password: str = ""
    bearer_token: str | None = None
    channel: str = "email"
    self_address: str | None = None
    max_attachment_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES
    max_inbound_attachment_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES
    reconnect_base_s: float = 1.0
    reconnect_max_s: float = 60.0
    send_retry_attempts: int = 3
    send_retry_base_s: float = 0.5
    sse_ping_s: int = 30
    catchup_page_size: int = 50
    verify_tls: bool = True


@dataclasses.dataclass(frozen=True, slots=True)
class JmapSession:
    """Cached JMAP session discovery metadata and resolved mailbox/identity IDs."""

    account_id: str
    api_url: str
    upload_url: str
    download_url: str
    event_source_url: str
    capabilities: frozenset[str] = frozenset()
    mailboxes_by_role: dict[str, str] = dataclasses.field(default_factory=dict)
    junk_mailbox_ids: frozenset[str] = frozenset()
    identity_id: str | None = None
    identity_email: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class _ThreadMeta:
    message_ids: tuple[str, ...]
    references: tuple[str, ...]
    subject: str
    reply_address: str | None


def _read_password_file(path: Path) -> str:
    if os.name == "posix":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            logger.warning(
                "JMAP password file %s has overly permissive mode %o; run: chmod 600 %s",
                path,
                mode,
                path,
            )
    return path.read_text(encoding="utf-8").strip()


def load_password(password: str | None = None, password_file: Path | None = None) -> str:
    """Resolve the JMAP password from argument, password file, or environment."""
    if password and password.strip():
        return password.strip()

    key_path = password_file if password_file is not None else DEFAULT_PASSWORD_FILE
    if key_path.is_file():
        value = _read_password_file(key_path)
        if value:
            return value

    env_val = os.getenv("QUARTZ_JMAP_PASSWORD", "").strip()
    if env_val:
        return env_val

    raise ValueError(
        "JMAP password not found. Provide it via --password-file "
        f"(default {DEFAULT_PASSWORD_FILE}, recommended chmod 600) or the QUARTZ_JMAP_PASSWORD environment variable."
    )


def _resolve_session_url(server_url: str) -> str:
    cleaned = server_url.strip()
    if not cleaned:
        raise ValueError("JMAP server_url must not be empty")
    parsed = urlsplit(cleaned)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Invalid JMAP server_url: {server_url!r}")
    if parsed.path in {"", "/"}:
        return urlunsplit((parsed.scheme, parsed.netloc, "/.well-known/jmap", "", ""))
    return cleaned.rstrip("/")


def _expand_url_template(template: str, variables: Mapping[str, str]) -> str:
    result = template
    for key, value in variables.items():
        result = result.replace(f"{{{key}}}", value)
    return result


def _build_event_source_url(template: str, ping_s: int) -> str:
    expanded = _expand_url_template(
        template,
        {"types": "Email", "closeafter": "no", "ping": str(ping_s)},
    )
    parsed = urlsplit(expanded)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    changed = False
    for key, value in (("types", "Email"), ("closeafter", "no"), ("ping", str(ping_s))):
        if key not in params:
            params[key] = value
            changed = True
    if not changed:
        return expanded
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(params), parsed.fragment))


def _strip_angle_brackets(msg_id: str) -> str:
    cleaned = msg_id.strip()
    if cleaned.startswith("<") and cleaned.endswith(">") and len(cleaned) >= 2:
        return cleaned[1:-1].strip()
    return cleaned


def _format_header_msgid(msg_id: str) -> str:
    bare = _strip_angle_brackets(msg_id)
    return f"<{bare}>" if bare else ""


def _extract_id_list(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        bare = _strip_angle_brackets(value)
        return (bare,) if bare else ()
    if not isinstance(value, list):
        return ()
    items: list[str] = []
    for entry in value:
        if isinstance(entry, str):
            bare = _strip_angle_brackets(entry)
            if bare:
                items.append(bare)
    return tuple(items)


def _extract_first_address(raw_list: Any) -> tuple[str, str | None]:
    if not isinstance(raw_list, list) or not raw_list:
        return "", None
    first = raw_list[0]
    if not isinstance(first, Mapping):
        return "", None
    email = str(first.get("email") or "").strip().lower()
    raw_name = first.get("name")
    name = str(raw_name).strip() if raw_name else None
    return email, name or None


def _collect_body_part_text(parts: Any, body_values: Mapping[str, Any]) -> str:
    if not isinstance(parts, list):
        return ""
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        part_id = part.get("partId")
        if not part_id:
            continue
        entry = body_values.get(str(part_id))
        if isinstance(entry, Mapping):
            val = entry.get("value")
            if isinstance(val, str) and val:
                chunks.append(val)
    return "\n".join(chunks)


def _extract_jmap_headers(raw: Mapping[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    raw_headers = raw.get("headers")
    if isinstance(raw_headers, list):
        for entry in raw_headers:
            if not isinstance(entry, Mapping):
                continue
            name = str(entry.get("name") or "").strip().lower()
            if not name:
                continue
            value = str(entry.get("value") or "").strip()
            headers[name] = value
    elif isinstance(raw_headers, Mapping):
        headers = {str(k).lower(): str(v).strip() for k, v in raw_headers.items()}

    if "message-id" not in headers:
        msg_ids = _extract_id_list(raw.get("messageId"))
        if msg_ids:
            headers["message-id"] = _format_header_msgid(msg_ids[0])
    if "in-reply-to" not in headers:
        in_reply_to = _extract_id_list(raw.get("inReplyTo"))
        if in_reply_to:
            headers["in-reply-to"] = " ".join(_format_header_msgid(mid) for mid in in_reply_to)
    if "references" not in headers:
        references = _extract_id_list(raw.get("references"))
        if references:
            headers["references"] = " ".join(_format_header_msgid(mid) for mid in references)
    return headers


def _extract_jmap_attachments(raw: Mapping[str, Any]) -> tuple[InboundAttachment, ...]:
    raw_atts = raw.get("attachments")
    if not isinstance(raw_atts, list):
        return ()
    items: list[InboundAttachment] = []
    for att in raw_atts:
        if not isinstance(att, Mapping):
            continue
        blob_id = str(att.get("blobId") or "").strip()
        if not blob_id:
            continue
        filename = str(att.get("name") or "attachment")
        content_type = str(att.get("type") or "application/octet-stream")
        raw_size = att.get("size")
        size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) else None
        items.append(
            InboundAttachment(
                attachment_id=blob_id,
                filename=filename,
                content_type=content_type,
                size=size,
            )
        )
    return tuple(items)


def _extract_keywords(raw: Mapping[str, Any]) -> tuple[str, ...]:
    kw = raw.get("keywords")
    if not isinstance(kw, Mapping):
        return ()
    return tuple(sorted(str(k) for k, v in kw.items() if v))


def _is_spam_email(
    raw: Mapping[str, Any],
    keywords: tuple[str, ...],
    junk_mailbox_ids: frozenset[str],
) -> bool:
    if any(k.lower() == "$junk" for k in keywords):
        return True
    mailbox_ids = raw.get("mailboxIds")
    if isinstance(mailbox_ids, Mapping) and junk_mailbox_ids:
        return any(mb_id in junk_mailbox_ids for mb_id, present in mailbox_ids.items() if present)
    return False


def _extract_thread_meta(raw: Mapping[str, Any]) -> _ThreadMeta:
    reply_email, _ = _extract_first_address(raw.get("replyTo"))
    if not reply_email:
        reply_email, _ = _extract_first_address(raw.get("from"))
    return _ThreadMeta(
        message_ids=_extract_id_list(raw.get("messageId")),
        references=_extract_id_list(raw.get("references")),
        subject=str(raw.get("subject") or ""),
        reply_address=reply_email or None,
    )


def parse_jmap_email(
    raw: Mapping[str, Any],
    *,
    channel: str = "email",
    junk_mailbox_ids: frozenset[str] = frozenset(),
) -> InboundMessage:
    """Normalize a JMAP ``Email`` object (RFC 8621) into an :class:`InboundMessage`."""
    message_id = str(raw.get("id") or "")
    thread_id = str(raw.get("threadId") or message_id)
    sender, sender_name = _extract_first_address(raw.get("from"))
    subject = str(raw.get("subject") or "")
    timestamp = str(raw.get("receivedAt") or raw.get("sentAt") or "")

    raw_body_values = raw.get("bodyValues")
    body_values: Mapping[str, Any] = raw_body_values if isinstance(raw_body_values, Mapping) else {}
    plain = _collect_body_part_text(raw.get("textBody"), body_values)
    html_text = _collect_body_part_text(raw.get("htmlBody"), body_values)

    if plain.strip():
        raw_text = plain
        text = strip_quoted_reply(plain)
    elif html_text.strip():
        raw_text = strip_html(html_text)
        text = strip_quoted_reply(raw_text)
    else:
        preview = str(raw.get("preview") or "")
        raw_text = preview
        text = preview

    keywords = _extract_keywords(raw)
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
        labels=keywords,
        headers=_extract_jmap_headers(raw),
        attachments=_extract_jmap_attachments(raw),
        is_authenticated=True,
        is_spam=_is_spam_email(raw, keywords, junk_mailbox_ids),
    )


def _find_method_response(
    payload: Mapping[str, Any],
    call_id: str,
) -> tuple[str, Mapping[str, Any]]:
    responses = payload.get("methodResponses")
    if not isinstance(responses, list):
        raise RuntimeError("Invalid JMAP response: missing methodResponses")
    for entry in responses:
        if not isinstance(entry, list) or len(entry) < 3:
            continue
        name, body, resp_id = entry[0], entry[1], entry[2]
        if resp_id == call_id:
            if not isinstance(body, Mapping):
                raise RuntimeError(f"Invalid JMAP response body for call {call_id}")
            return str(name), body
    raise RuntimeError(f"JMAP response missing call id {call_id!r}")


def _extract_mailboxes(raw_list: Any) -> tuple[dict[str, str], frozenset[str]]:
    by_role: dict[str, str] = {}
    junk_ids: set[str] = set()
    if not isinstance(raw_list, list):
        return by_role, frozenset()
    for mb in raw_list:
        if not isinstance(mb, Mapping):
            continue
        mb_id = str(mb.get("id") or "").strip()
        if not mb_id:
            continue
        role = str(mb.get("role") or "").strip().lower()
        name = str(mb.get("name") or "").strip().lower()
        if role and role not in by_role:
            by_role[role] = mb_id
        if role == "junk" or name in {"junk", "spam"}:
            junk_ids.add(mb_id)
    return by_role, frozenset(junk_ids)


def _choose_identity(
    raw_list: Any,
    preferred_email: str,
) -> tuple[str | None, str | None]:
    if not isinstance(raw_list, list):
        return None, None
    preferred = preferred_email.strip().lower()
    fallback: tuple[str | None, str | None] = (None, None)
    for ident in raw_list:
        if not isinstance(ident, Mapping):
            continue
        ident_id = str(ident.get("id") or "").strip()
        email = str(ident.get("email") or "").strip().lower()
        if not ident_id:
            continue
        if fallback[0] is None:
            fallback = (ident_id, email or None)
        if preferred and email == preferred:
            return ident_id, email or None
    return fallback


def _unique_dest_path(dest_dir: Path, safe_name: str, attachment_id: str) -> Path:
    candidate = dest_dir / safe_name
    if not candidate.exists():
        return candidate
    p = Path(safe_name)
    stem, suffix = p.stem, p.suffix
    short_id = re.sub(r"[^A-Za-z0-9_-]", "", attachment_id)[:12]
    if short_id:
        alt = dest_dir / f"{stem}_{short_id}{suffix}"
        if not alt.exists():
            return alt
    n = 1
    while True:
        alt = dest_dir / f"{stem}_{n}{suffix}"
        if not alt.exists():
            return alt
        n += 1


def _write_unique_bytes(dest_dir: Path, safe_name: str, attachment_id: str, data: bytes) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = _unique_dest_path(dest_dir, safe_name, attachment_id)
    resolved_dir = dest_dir.resolve()
    if resolved_dir not in dest.resolve().parents:
        raise ValueError(f"Refusing to write attachment outside {dest_dir}: {safe_name!r}")
    dest.write_bytes(data)
    return dest


def _read_outbound_attachment(att: OutboundAttachment, max_bytes: int) -> tuple[bytes | None, str | None]:
    safe_name = sanitize_filename(att.filename)
    if not att.path.is_file():
        logger.warning("Skipping missing outbound attachment: %s", att.path)
        return None, f"[Note: Skipped missing attachment '{safe_name}'.]"
    size = att.path.stat().st_size
    if size > max_bytes:
        limit_mb = max_bytes / (1024 * 1024)
        logger.warning(
            "Skipping outbound attachment %s (%d bytes exceeds %d byte limit)",
            att.path,
            size,
            max_bytes,
        )
        return None, f"[Note: Skipped attachment '{safe_name}' (exceeds {limit_mb:.0f} MB limit).]"
    return att.path.read_bytes(), None


def _build_threading_headers(
    in_reply_to: str | None,
    parent: _ThreadMeta | None,
) -> tuple[list[str], list[str]]:
    if not in_reply_to:
        return [], []
    if parent is not None and parent.message_ids:
        in_reply_ids = list(parent.message_ids)
        refs: list[str] = []
        for mid in (*parent.references, *parent.message_ids):
            if mid and mid not in refs:
                refs.append(mid)
        return in_reply_ids, refs
    if "@" in in_reply_to:
        bare = _strip_angle_brackets(in_reply_to)
        return ([bare], [bare]) if bare else ([], [])
    return [], []


def _format_reply_subject(reply_subject: str | None, parent: _ThreadMeta | None, is_reply: bool) -> str:
    subject = (reply_subject or "").strip() or (parent.subject.strip() if parent is not None else "")
    if not subject:
        return "Quartz update"
    if is_reply and not _REPLY_PREFIX_RE.match(subject):
        return f"Re: {subject}"
    return subject


def _dedupe_strings(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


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
    if not text and has_attachments:
        text = "(See attached file(s).)"
    return text, html_body


class JmapAdapter:
    """ChannelAdapter implementation backed by JMAP (RFC 8620 / RFC 8621)."""

    def __init__(
        self,
        config: JmapConfig,
        *,
        http_client: httpx2.AsyncClient | None = None,
        is_known: Callable[[str], bool] | None = None,
    ) -> None:
        self._config = config
        self._owns_client = http_client is None
        self._client = http_client or httpx2.AsyncClient(timeout=30.0, verify=config.verify_tls)
        self._is_known = is_known
        self._session: JmapSession | None = None
        self._last_email_state: str | None = None
        self._thread_meta: OrderedDict[str, _ThreadMeta] = OrderedDict()
        self._closed = False
        self._active_sse_response: httpx2.Response | None = None

    def set_known_check(self, fn: Callable[[str], bool] | None) -> None:
        """Register a fast predicate returning True for already-processed message IDs."""
        self._is_known = fn

    @property
    def name(self) -> str:
        return self._config.channel

    @property
    def self_address(self) -> str:
        if self._config.self_address:
            return self._config.self_address.strip().lower()
        if self._session is not None and self._session.identity_email:
            return self._session.identity_email.lower()
        return self._config.username.strip().lower()

    @property
    def session(self) -> JmapSession | None:
        return self._session

    def _request_auth(self) -> tuple[httpx2.Auth | None, dict[str, str]]:
        if self._config.bearer_token:
            return None, {"Authorization": f"Bearer {self._config.bearer_token}"}
        if self._config.username or self._config.password:
            return httpx2.BasicAuth(self._config.username, self._config.password), {}
        return None, {}

    def _retry_delay(self, attempt: int) -> float:
        base = self._config.send_retry_base_s * (2**attempt)
        return base * random.uniform(0.75, 1.25)

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> httpx2.Response:
        auth, auth_headers = self._request_auth()
        headers = {**auth_headers, **(dict(extra_headers) if extra_headers else {})}
        attempts = max(1, self._config.send_retry_attempts)
        last_attempt = attempts - 1
        for attempt in range(attempts):
            try:
                resp = await self._client.request(
                    method,
                    url,
                    json=json_body,
                    content=content,
                    headers=headers,
                    auth=auth,
                )
            except httpx2.TransportError as exc:
                if attempt >= last_attempt:
                    raise
                delay = self._retry_delay(attempt)
                logger.warning("JMAP %s transport error (%s); retrying in %.2fs", method, exc, delay)
                await asyncio.sleep(delay)
                continue
            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < last_attempt:
                delay = self._retry_delay(attempt)
                logger.warning("JMAP %s returned HTTP %d; retrying in %.2fs", method, resp.status_code, delay)
                await asyncio.sleep(delay)
                continue
            resp.raise_for_status()
            return resp
        raise RuntimeError("unreachable retry loop termination")

    async def _jmap_call(
        self,
        session: JmapSession,
        method_calls: list[list[Any]],
        *,
        using: tuple[str, ...] = (JMAP_CORE_CAPABILITY, JMAP_MAIL_CAPABILITY),
    ) -> dict[str, Any]:
        payload = {"using": list(using), "methodCalls": method_calls}
        resp = await self._request_with_retry("POST", session.api_url, json_body=payload)
        data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError("Invalid JMAP response: expected JSON object")
        return data

    async def discover_session(self) -> JmapSession:
        """Discover the JMAP session, mailbox role IDs, and sender identity."""
        session_url = _resolve_session_url(self._config.server_url)
        resp = await self._request_with_retry("GET", session_url)
        data = resp.json()
        if not isinstance(data, Mapping):
            raise RuntimeError("Invalid JMAP session payload: expected JSON object")

        primary_accounts = data.get("primaryAccounts")
        if not isinstance(primary_accounts, Mapping):
            raise ValueError("JMAP session missing primaryAccounts")
        account_id = str(primary_accounts.get(JMAP_MAIL_CAPABILITY) or "").strip()
        if not account_id:
            raise ValueError(f"JMAP session missing primary account for {JMAP_MAIL_CAPABILITY}")

        api_url = str(data.get("apiUrl") or "").strip()
        upload_url = str(data.get("uploadUrl") or "").strip()
        download_url = str(data.get("downloadUrl") or "").strip()
        event_source_url = str(data.get("eventSourceUrl") or "").strip()
        if not api_url:
            raise ValueError("JMAP session missing apiUrl")

        raw_caps = data.get("capabilities")
        capabilities = frozenset(str(k) for k in raw_caps) if isinstance(raw_caps, Mapping) else frozenset()

        prelim = JmapSession(
            account_id=account_id,
            api_url=api_url,
            upload_url=upload_url,
            download_url=download_url,
            event_source_url=event_source_url,
            capabilities=capabilities,
        )
        bootstrap = await self._jmap_call(
            prelim,
            [
                ["Mailbox/get", {"accountId": account_id, "properties": ["id", "name", "role"]}, "mb"],
                ["Identity/get", {"accountId": account_id, "properties": ["id", "email", "name"]}, "id"],
            ],
            using=(JMAP_CORE_CAPABILITY, JMAP_MAIL_CAPABILITY, JMAP_SUBMISSION_CAPABILITY),
        )
        mb_name, mb_body = _find_method_response(bootstrap, "mb")
        if mb_name == "error":
            raise RuntimeError(f"Mailbox/get failed: {mb_body}")
        mailboxes_by_role, junk_ids = _extract_mailboxes(mb_body.get("list"))

        id_name, id_body = _find_method_response(bootstrap, "id")
        if id_name == "error":
            logger.warning("Identity/get failed (%s); outbound sending will require a valid identity", id_body)
            identity_id, identity_email = None, None
        else:
            preferred = self._config.self_address or self._config.username
            identity_id, identity_email = _choose_identity(id_body.get("list"), preferred)

        session = JmapSession(
            account_id=account_id,
            api_url=api_url,
            upload_url=upload_url,
            download_url=download_url,
            event_source_url=event_source_url,
            capabilities=capabilities,
            mailboxes_by_role=mailboxes_by_role,
            junk_mailbox_ids=junk_ids,
            identity_id=identity_id,
            identity_email=identity_email,
        )
        self._session = session
        return session

    async def _ensure_session(self) -> JmapSession:
        if self._session is None:
            return await self.discover_session()
        return self._session

    def _cache_thread_meta(self, email_id: str, raw: Mapping[str, Any]) -> None:
        if not email_id:
            return
        self._thread_meta[email_id] = _extract_thread_meta(raw)
        self._thread_meta.move_to_end(email_id)
        while len(self._thread_meta) > _MAX_THREAD_META_CACHE:
            self._thread_meta.popitem(last=False)

    async def _filter_unknown_ids(self, email_ids: list[str]) -> list[str]:
        if not email_ids or self._is_known is None:
            return email_ids
        is_known = self._is_known
        known = await asyncio.to_thread(
            lambda ids, check=is_known: {mid for mid in ids if check(mid)},
            email_ids,
        )
        return [mid for mid in email_ids if mid not in known]

    async def _fetch_emails_by_ids(self, session: JmapSession, email_ids: list[str]) -> list[dict[str, Any]]:
        if not email_ids:
            return []
        resp = await self._jmap_call(
            session,
            [
                [
                    "Email/get",
                    {
                        "accountId": session.account_id,
                        "ids": email_ids,
                        "properties": list(_EMAIL_GET_PROPERTIES),
                        "fetchTextBodyValues": True,
                        "fetchHTMLBodyValues": True,
                        "maxBodyValueBytes": DEFAULT_MAX_BODY_VALUE_BYTES,
                    },
                    "get",
                ]
            ],
        )
        name, body = _find_method_response(resp, "get")
        if name == "error":
            raise RuntimeError(f"Email/get failed: {body}")
        raw_list = body.get("list")
        if not isinstance(raw_list, list):
            return []
        items = [item for item in raw_list if isinstance(item, dict)]
        for item in items:
            self._cache_thread_meta(str(item.get("id") or ""), item)
        return items

    async def _query_unseen_inbox_ids(
        self,
        session: JmapSession,
        inbox_id: str,
        *,
        position: int = 0,
        limit: int | None = None,
    ) -> tuple[list[str], int | None, str | None]:
        page_limit = limit if limit is not None else self._config.catchup_page_size
        resp = await self._jmap_call(
            session,
            [
                [
                    "Email/query",
                    {
                        "accountId": session.account_id,
                        "filter": {"inMailbox": inbox_id, "notKeyword": "$seen"},
                        "sort": [{"property": "receivedAt", "isAscending": True}],
                        "position": position,
                        "limit": page_limit,
                    },
                    "q",
                ]
            ],
        )
        name, body = _find_method_response(resp, "q")
        if name == "error":
            raise RuntimeError(f"Email/query failed: {body}")
        raw_ids = body.get("ids")
        ids = [str(x) for x in raw_ids if x] if isinstance(raw_ids, list) else []
        raw_total = body.get("total")
        total = int(raw_total) if isinstance(raw_total, int) and not isinstance(raw_total, bool) else None
        raw_state = body.get("queryState")
        query_state = str(raw_state) if raw_state else None
        return ids, total, query_state

    async def _dispatch_emails(
        self,
        session: JmapSession,
        raw_emails: list[dict[str, Any]],
        on_message: MessageHandler,
    ) -> int:
        count = 0
        for item in raw_emails:
            msg = parse_jmap_email(
                item,
                channel=self.name,
                junk_mailbox_ids=session.junk_mailbox_ids,
            )
            await on_message(msg)
            count += 1
        return count

    async def catch_up(self, on_message: MessageHandler) -> int:
        """Query unseen inbox messages (paginated) and dispatch them oldest-first."""
        session = await self._ensure_session()
        inbox_id = session.mailboxes_by_role.get("inbox")
        if not inbox_id:
            logger.warning("JMAP account %s has no mailbox with role 'inbox'", session.account_id)
            return 0

        candidate_ids: list[str] = []
        seen_ids: set[str] = set()
        page_size = max(1, self._config.catchup_page_size)
        for page_idx in range(MAX_CATCHUP_PAGES):
            position = page_idx * page_size
            page_ids, total, query_state = await self._query_unseen_inbox_ids(
                session,
                inbox_id,
                position=position,
                limit=page_size,
            )
            if query_state and self._last_email_state is None:
                self._last_email_state = query_state
            deduped = _dedupe_strings([mid for mid in page_ids if mid not in seen_ids])
            seen_ids.update(deduped)
            unknown_ids = await self._filter_unknown_ids(deduped)
            candidate_ids.extend(unknown_ids)
            if len(page_ids) < page_size:
                break
            if total is not None and position + len(page_ids) >= total:
                break

        raw_emails = await self._fetch_emails_by_ids(session, candidate_ids)
        return await self._dispatch_emails(session, raw_emails, on_message)

    def _is_unseen_inbox_email(self, raw: Mapping[str, Any], inbox_id: str) -> bool:
        mailbox_ids = raw.get("mailboxIds")
        if not isinstance(mailbox_ids, Mapping) or not mailbox_ids.get(inbox_id):
            return False
        keywords = raw.get("keywords")
        return not (isinstance(keywords, Mapping) and keywords.get("$seen"))

    async def _fetch_changes_since(
        self,
        session: JmapSession,
        since_state: str,
        inbox_id: str,
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        resp = await self._jmap_call(
            session,
            [
                [
                    "Email/changes",
                    {"accountId": session.account_id, "sinceState": since_state, "maxChanges": 50},
                    "ch",
                ]
            ],
        )
        name, body = _find_method_response(resp, "ch")
        if name == "error":
            return None, None
        raw_new_state = body.get("newState")
        new_state = str(raw_new_state) if raw_new_state else None
        raw_created = body.get("created")
        created_ids = [str(x) for x in raw_created if x] if isinstance(raw_created, list) else []
        unknown_ids = await self._filter_unknown_ids(_dedupe_strings(created_ids))
        if not unknown_ids:
            return [], new_state
        emails = await self._fetch_emails_by_ids(session, unknown_ids)
        filtered = [item for item in emails if self._is_unseen_inbox_email(item, inbox_id)]
        return filtered, new_state

    async def _handle_state_change(
        self,
        session: JmapSession,
        event_data: Mapping[str, Any],
        on_message: MessageHandler,
    ) -> None:
        changed = event_data.get("changed")
        if not isinstance(changed, Mapping):
            return
        acct_changes = changed.get(session.account_id)
        if not isinstance(acct_changes, Mapping) or "Email" not in acct_changes:
            return
        new_state = str(acct_changes["Email"])
        if new_state == self._last_email_state:
            return
        inbox_id = session.mailboxes_by_role.get("inbox")
        if not inbox_id:
            self._last_email_state = new_state
            return

        if self._last_email_state is not None:
            changed_emails, reported_state = await self._fetch_changes_since(
                session,
                self._last_email_state,
                inbox_id,
            )
            if changed_emails is not None:
                self._last_email_state = reported_state or new_state
                await self._dispatch_emails(session, changed_emails, on_message)
                return

        page_ids, _, _ = await self._query_unseen_inbox_ids(session, inbox_id)
        unknown_ids = await self._filter_unknown_ids(_dedupe_strings(page_ids))
        emails = await self._fetch_emails_by_ids(session, unknown_ids)
        self._last_email_state = new_state
        await self._dispatch_emails(session, emails, on_message)

    async def _consume_sse_stream(self, session: JmapSession, on_message: MessageHandler) -> None:
        sse_url = _build_event_source_url(session.event_source_url, self._config.sse_ping_s)
        auth, auth_headers = self._request_auth()
        headers = {**auth_headers, "Accept": "text/event-stream"}
        read_timeout = max(90.0, float(self._config.sse_ping_s) * 3.0)
        timeout = httpx2.Timeout(connect=30.0, read=read_timeout, write=30.0, pool=30.0)
        async with self._client.stream("GET", sse_url, headers=headers, auth=auth, timeout=timeout) as resp:
            self._active_sse_response = resp
            resp.raise_for_status()
            async for sse in httpx2.EventSource(resp):
                if self._closed:
                    return
                if sse.event != "state" or not sse.data:
                    continue
                payload = sse.json()
                if isinstance(payload, Mapping):
                    await self._handle_state_change(session, payload, on_message)

    async def _close_active_sse(self) -> None:
        resp = self._active_sse_response
        self._active_sse_response = None
        if resp is None:
            return
        with suppress(Exception):
            await resp.aclose()

    async def start(self, on_message: MessageHandler) -> None:
        """Listen to JMAP SSE state changes and reconnect with backoff until closed."""
        backoff = self._config.reconnect_base_s
        connected_once = False

        while not self._closed:
            try:
                session = await self._ensure_session()
                if not session.event_source_url:
                    raise ValueError("JMAP session missing eventSourceUrl")
                if connected_once:
                    await self.catch_up(on_message)
                connected_once = True
                backoff = self._config.reconnect_base_s
                await self._consume_sse_stream(session, on_message)
            except asyncio.CancelledError:
                raise
            except (httpx2.HTTPError, OSError, ValueError, RuntimeError) as exc:
                if self._closed:
                    return
                delay = backoff * random.uniform(0.75, 1.25)
                logger.warning("JMAP SSE disconnected (%s); reconnecting in %.2fs", exc, delay)
                await self._close_active_sse()
                await asyncio.sleep(delay)
                backoff = min(backoff * 2, self._config.reconnect_max_s)
                continue
            finally:
                await self._close_active_sse()

            if self._closed:
                return
            delay = backoff * random.uniform(0.75, 1.25)
            await asyncio.sleep(delay)
            backoff = min(backoff * 2, self._config.reconnect_max_s)

    async def _upload_attachment(self, session: JmapSession, att: OutboundAttachment) -> tuple[dict[str, str] | None, str | None]:
        if not session.upload_url:
            raise ValueError("JMAP session missing uploadUrl")
        data, note = await asyncio.to_thread(
            _read_outbound_attachment,
            att,
            self._config.max_attachment_bytes,
        )
        if data is None:
            return None, note
        safe_name = sanitize_filename(att.filename)
        upload_url = _expand_url_template(session.upload_url, {"accountId": quote(session.account_id, safe="")})
        resp = await self._request_with_retry(
            "POST",
            upload_url,
            content=data,
            extra_headers={"Content-Type": att.content_type},
        )
        body = resp.json()
        if not isinstance(body, Mapping) or not body.get("blobId"):
            raise RuntimeError(f"JMAP blob upload failed for {safe_name!r}: missing blobId")
        blob_ref = {
            "blobId": str(body["blobId"]),
            "type": str(body.get("type") or att.content_type),
            "name": safe_name,
            "disposition": "attachment",
        }
        return blob_ref, None

    async def _resolve_parent_meta(self, session: JmapSession, in_reply_to: str | None) -> _ThreadMeta | None:
        if not in_reply_to or "@" in in_reply_to or "<" in in_reply_to:
            return None
        cached = self._thread_meta.get(in_reply_to)
        if cached is not None:
            self._thread_meta.move_to_end(in_reply_to)
            return cached
        resp = await self._jmap_call(
            session,
            [
                [
                    "Email/get",
                    {
                        "accountId": session.account_id,
                        "ids": [in_reply_to],
                        "properties": list(_PARENT_GET_PROPERTIES),
                    },
                    "parent",
                ]
            ],
        )
        name, body = _find_method_response(resp, "parent")
        if name == "error":
            return None
        raw_list = body.get("list")
        if not isinstance(raw_list, list) or not raw_list or not isinstance(raw_list[0], Mapping):
            return None
        meta = _extract_thread_meta(raw_list[0])
        self._cache_thread_meta(in_reply_to, raw_list[0])
        return meta

    async def _upload_all_attachments(
        self,
        session: JmapSession,
        attachments: tuple[OutboundAttachment, ...],
    ) -> tuple[list[dict[str, str]], list[str]]:
        uploaded: list[dict[str, str]] = []
        skipped_notes: list[str] = []
        for att in attachments:
            blob_ref, note = await self._upload_attachment(session, att)
            if note is not None:
                skipped_notes.append(note)
            if blob_ref is not None:
                uploaded.append(blob_ref)
        return uploaded, skipped_notes

    async def _fetch_email_thread_id(self, session: JmapSession, email_id: str) -> str | None:
        try:
            resp = await self._jmap_call(
                session,
                [
                    [
                        "Email/get",
                        {
                            "accountId": session.account_id,
                            "ids": [email_id],
                            "properties": ["threadId"],
                        },
                        "tid",
                    ]
                ],
            )
            name, body = _find_method_response(resp, "tid")
            if name == "error":
                logger.debug("Email/get for threadId of %s failed: %s", email_id, body)
                return None
            raw_list = body.get("list")
            if isinstance(raw_list, list) and raw_list and isinstance(raw_list[0], Mapping):
                tid = raw_list[0].get("threadId")
                if tid:
                    return str(tid)
        except (httpx2.HTTPError, RuntimeError, ValueError) as exc:
            logger.debug("Failed fetching threadId for JMAP email %s: %s", email_id, exc)
        return None

    async def _submit_email(
        self,
        session: JmapSession,
        *,
        recipient: str,
        subject: str,
        text: str,
        html_body: str | None,
        attachments: tuple[OutboundAttachment, ...],
        in_reply_to: str | None = None,
        parent: _ThreadMeta | None = None,
    ) -> tuple[str | None, str | None]:
        if not session.identity_id:
            raise ValueError("Cannot send JMAP email: no sender Identity resolved")

        drafts_id = session.mailboxes_by_role.get("drafts")
        sent_id = session.mailboxes_by_role.get("sent")
        initial_mailbox_id = drafts_id or sent_id
        if not initial_mailbox_id:
            raise ValueError("Cannot send JMAP email: neither 'drafts' nor 'sent' mailbox found")

        uploaded_atts, skipped_notes = await self._upload_all_attachments(session, attachments)
        text, html_body = _apply_skipped_notes(
            text,
            html_body,
            skipped_notes,
            has_attachments=bool(uploaded_atts),
        )

        body_values: dict[str, dict[str, str]] = {"text": {"value": text}}
        email_obj: dict[str, Any] = {
            "mailboxIds": {initial_mailbox_id: True},
            "keywords": {"$draft": True, "$seen": True},
            "from": [{"email": self.self_address}],
            "to": [{"email": recipient}],
            "subject": subject,
            "textBody": [{"partId": "text", "type": "text/plain"}],
            "bodyValues": body_values,
        }
        in_reply_ids, references_ids = _build_threading_headers(in_reply_to, parent)
        if in_reply_ids:
            email_obj["inReplyTo"] = in_reply_ids
        if references_ids:
            email_obj["references"] = references_ids
        if html_body is not None:
            email_obj["htmlBody"] = [{"partId": "html", "type": "text/html"}]
            body_values["html"] = {"value": html_body}
        if uploaded_atts:
            email_obj["attachments"] = uploaded_atts

        success_patch: dict[str, Any] = {"keywords/$draft": None, "keywords/$seen": True}
        if sent_id:
            success_patch["mailboxIds"] = {sent_id: True}

        resp = await self._jmap_call(
            session,
            [
                ["Email/set", {"accountId": session.account_id, "create": {"draft": email_obj}}, "0"],
                [
                    "EmailSubmission/set",
                    {
                        "accountId": session.account_id,
                        "create": {"sub": {"identityId": session.identity_id, "emailId": "#draft"}},
                        "onSuccessUpdateEmail": {"#sub": success_patch},
                    },
                    "1",
                ],
            ],
            using=(JMAP_CORE_CAPABILITY, JMAP_MAIL_CAPABILITY, JMAP_SUBMISSION_CAPABILITY),
        )
        email_name, email_res = _find_method_response(resp, "0")
        if email_name == "error" or email_res.get("notCreated"):
            raise RuntimeError(f"JMAP Email/set failed: {email_res}")
        sub_name, sub_res = _find_method_response(resp, "1")
        if sub_name == "error" or sub_res.get("notCreated"):
            raise RuntimeError(f"JMAP EmailSubmission/set failed: {sub_res}")

        created = email_res.get("created")
        if isinstance(created, Mapping) and isinstance(created.get("draft"), Mapping):
            draft = created["draft"]
            raw_id = draft.get("id")
            raw_tid = draft.get("threadId")
            return (str(raw_id) if raw_id else None), (str(raw_tid) if raw_tid else None)
        return None, None

    async def send_reply(self, reply: OutboundReply) -> str | None:
        """Upload attachments and send a reply atomically via ``Email/set`` + ``EmailSubmission/set``."""
        session = await self._ensure_session()
        parent = await self._resolve_parent_meta(session, reply.in_reply_to)
        recipient = (reply.recipient or "").strip() or (parent.reply_address if parent is not None else "") or ""
        if not recipient:
            raise ValueError("Cannot send JMAP reply without a recipient email address")

        created_id, _ = await self._submit_email(
            session,
            recipient=recipient,
            subject=_format_reply_subject(reply.subject, parent, bool(reply.in_reply_to)),
            text=reply.text,
            html_body=reply.html,
            attachments=reply.attachments,
            in_reply_to=reply.in_reply_to,
            parent=parent,
        )
        return created_id

    async def send_new_thread(self, message: OutboundMessage) -> OutboundSent:
        """Upload attachments and send a new email thread without reply headers or ``Re:`` prefix."""
        recipient = message.recipient.strip()
        if not recipient:
            raise ValueError("Cannot send JMAP message without a recipient email address")
        session = await self._ensure_session()
        subject = message.subject.strip() or "Quartz update"
        created_id, thread_id = await self._submit_email(
            session,
            recipient=recipient,
            subject=subject,
            text=message.text,
            html_body=message.html,
            attachments=message.attachments,
        )
        if not thread_id and created_id:
            thread_id = await self._fetch_email_thread_id(session, created_id) or created_id
        if not thread_id:
            raise RuntimeError("JMAP Email/set did not return a created email id or threadId")
        return OutboundSent(thread_id=thread_id, message_id=created_id)

    async def mark_processed(self, message: InboundMessage) -> None:
        """Best-effort set ``$seen`` keyword on the remote JMAP message."""
        try:
            session = await self._ensure_session()
            await self._jmap_call(
                session,
                [
                    [
                        "Email/set",
                        {
                            "accountId": session.account_id,
                            "update": {message.message_id: {"keywords/$seen": True}},
                        },
                        "seen",
                    ]
                ],
            )
        except (httpx2.HTTPError, RuntimeError, ValueError) as exc:
            logger.debug("Failed to mark JMAP message %s as seen: %s", message.message_id, exc)

    async def _read_bounded_bytes(self, resp: httpx2.Response, label: str) -> bytes | None:
        raw_cl = resp.headers.get("content-length", "").strip()
        if raw_cl.isdigit() and int(raw_cl) > self._config.max_inbound_attachment_bytes:
            logger.warning(
                "Skipping oversized inbound attachment %s (Content-Length %s exceeds %d bytes)",
                label,
                raw_cl,
                self._config.max_inbound_attachment_bytes,
            )
            return None
        chunks: list[bytes] = []
        total = 0
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > self._config.max_inbound_attachment_bytes:
                logger.warning(
                    "Skipping oversized inbound attachment %s (exceeds %d bytes)",
                    label,
                    self._config.max_inbound_attachment_bytes,
                )
                return None
            chunks.append(chunk)
        return b"".join(chunks)

    async def download_attachment(
        self,
        message: InboundMessage,
        attachment: InboundAttachment,
        dest_dir: Path,
    ) -> Path | None:
        """Download a JMAP blob attachment into *dest_dir* with size and path safety checks."""
        safe_name = sanitize_filename(attachment.filename)
        try:
            session = await self._ensure_session()
            if not session.download_url:
                raise ValueError("JMAP session missing downloadUrl")
            url = _expand_url_template(
                session.download_url,
                {
                    "accountId": quote(session.account_id, safe=""),
                    "blobId": quote(attachment.attachment_id, safe=""),
                    "name": quote(safe_name, safe=""),
                    "type": quote(attachment.content_type, safe=""),
                },
            )
            auth, auth_headers = self._request_auth()
            async with self._client.stream("GET", url, headers=auth_headers, auth=auth) as resp:
                resp.raise_for_status()
                data = await self._read_bounded_bytes(resp, safe_name)
        except (httpx2.HTTPError, RuntimeError, ValueError) as exc:
            logger.warning("Failed to download JMAP attachment %s: %s", safe_name, exc)
            return None
        if data is None:
            return None
        return await asyncio.to_thread(_write_unique_bytes, dest_dir, safe_name, attachment.attachment_id, data)

    async def close(self) -> None:
        """Stop SSE listening and release HTTP client resources."""
        self._closed = True
        await self._close_active_sse()
        if self._owns_client:
            await self._client.aclose()
