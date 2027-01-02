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
import tempfile
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import httpx2

from quartz.channels.format import extract_email_address, sanitize_filename, strip_html, strip_quoted_reply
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
_MAX_CHANGES_PAGES = 10
_EMAIL_GET_CHUNK_SIZE = 50
_MAX_REFERENCES_LENGTH = 20
_MAX_REDIRECTS = 5
_MAX_THREAD_META_CACHE = 500
_MAX_RECENT_SENT_IDS = 200
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_SESSION_INVALIDATE_STATUS_CODES = frozenset({401, 404})
_AUTO_PRECEDENCE = frozenset({"bulk", "junk", "auto_reply", "list"})
_REPLY_PREFIX_RE = re.compile(r"^\s*re\s*:", re.IGNORECASE)
_AUTH_FAIL_RE = re.compile(r"\b(?:spf|dkim|dmarc)\s*=\s*(?:fail|softfail)\b", re.IGNORECASE)
_AUTH_PASS_RE = re.compile(r"\b(?:spf|dkim|dmarc)\s*=\s*pass\b", re.IGNORECASE)
_RFC6570_QUERY_RE = re.compile(r"\{([?&])([^}]+)\}")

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

_DOWNLOAD_FLUSH_BYTES = 1024 * 1024

_LIGHTWEIGHT_HEADER_PROPERTIES = (
    "id",
    "mailboxIds",
    "keywords",
    "threadId",
    "from",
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


def _is_same_origin(url_a: str, url_b: str) -> bool:
    a = urlsplit(url_a)
    b = urlsplit(url_b)
    scheme_a, scheme_b = a.scheme.lower(), b.scheme.lower()
    default_a = 443 if scheme_a == "https" else 80 if scheme_a == "http" else None
    default_b = 443 if scheme_b == "https" else 80 if scheme_b == "http" else None
    port_a = a.port if a.port is not None else default_a
    port_b = b.port if b.port is not None else default_b
    return scheme_a == scheme_b and (a.hostname or "").lower() == (b.hostname or "").lower() and port_a == port_b


def _resolve_redirect_url(current_url: str, location: str) -> str:
    next_url = urljoin(current_url, location)
    scheme = urlsplit(next_url).scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported redirect scheme in JMAP redirect URL: {next_url!r}")
    return next_url


def _resolve_session_field_url(base_url: str, raw_value: Any) -> str:
    value = str(raw_value or "").strip()
    if not value:
        return ""
    return urljoin(base_url, value)


def _expand_url_template(template: str, variables: Mapping[str, str]) -> str:
    def _replace_query(match: re.Match[str]) -> str:
        op = match.group(1)
        names = [part.strip() for part in match.group(2).split(",") if part.strip()]
        pairs = [(name, variables[name]) for name in names if name in variables]
        if not pairs:
            return ""
        return op + urlencode(pairs)

    result = _RFC6570_QUERY_RE.sub(_replace_query, template)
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


def _merge_jmap_header(headers: dict[str, str], name: str, value: str) -> None:
    if name not in headers:
        headers[name] = value
        return
    existing = headers[name]
    if name == "authentication-results":
        if value:
            headers[name] = f"{existing}\n{value}" if existing else value
        return
    if name == "auto-submitted":
        if existing.lower() in {"", "no"} and value.lower() not in {"", "no"}:
            headers[name] = value
        return
    if name == "x-autoreply":
        if existing.lower() in {"", "no", "false", "0"} and value.lower() not in {"", "no", "false", "0"}:
            headers[name] = value
        return
    if name == "x-auto-response-suppress":
        if existing.lower() in {"", "none"} and value.lower() not in {"", "none"}:
            headers[name] = value
        return
    if name == "precedence":
        if existing.lower() not in _AUTO_PRECEDENCE and value.lower() in _AUTO_PRECEDENCE:
            headers[name] = value
        return
    if name == "list-id":
        if not existing and value:
            headers[name] = value
        return
    if name == "reply-to":
        if value and value.lower() not in existing.lower():
            headers[name] = f"{existing}, {value}" if existing else value
        return
    headers[name] = value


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
            _merge_jmap_header(headers, name, value)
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
    if "reply-to" not in headers:
        raw_reply_to = raw.get("replyTo")
        if isinstance(raw_reply_to, list):
            addrs = [
                str(entry.get("email") or "").strip().lower()
                for entry in raw_reply_to
                if isinstance(entry, Mapping) and str(entry.get("email") or "").strip()
            ]
            if addrs:
                headers["reply-to"] = ", ".join(_dedupe_strings(addrs))
    return headers


def _check_is_authenticated(headers: Mapping[str, str]) -> bool:
    """Positive authentication only: a pass result from the receiving server.

    Fail closed: a missing/empty ``Authentication-Results`` header, or
    ``none``/``neutral``-only results, count as *unauthenticated*. Any
    explicit ``fail``/``softfail`` anywhere in the merged header value also
    fails, so a sender-injected "pass" header cannot hide the receiving
    server's own failure entry appended below it. The pass must appear in
    the first (outermost, most recently added by the receiving server)
    header instance; ``_extract_jmap_headers`` merges instances in wire
    order, outermost first. Locally delivered mail with no header at all
    can still be admitted by :class:`InboundGuard`'s explicit
    internal-domain exception -- that decision belongs to the policy
    layer, not to header parsing.
    """
    auth_results = headers.get("authentication-results", "")
    if not auth_results:
        return False
    if _AUTH_FAIL_RE.search(auth_results):
        return False
    first_instance = auth_results.splitlines()[0] if auth_results.splitlines() else ""
    return _AUTH_PASS_RE.search(first_instance) is not None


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
    headers = _extract_jmap_headers(raw)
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
        headers=headers,
        attachments=_extract_jmap_attachments(raw),
        is_authenticated=_check_is_authenticated(headers),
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
    preferred = extract_email_address(preferred_email) if preferred_email.strip() else ""
    fallback: tuple[str | None, str | None] = (None, None)
    for ident in raw_list:
        if not isinstance(ident, Mapping):
            continue
        ident_id = str(ident.get("id") or "").strip()
        raw_email = str(ident.get("email") or "").strip()
        email = extract_email_address(raw_email) if raw_email else ""
        if not ident_id:
            continue
        if fallback[0] is None:
            fallback = (ident_id, email or None)
        if preferred and email == preferred:
            return ident_id, email or None
    return fallback


def _publish_temp_file_unique(
    tmp_path: Path,
    dest_dir: Path,
    safe_name: str,
    attachment_id: str,
) -> Path:
    """Atomically publish *tmp_path* to a collision-free filename inside *dest_dir*."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dir = dest_dir.resolve()
    p = Path(safe_name)
    stem, suffix = p.stem, p.suffix
    short_id = re.sub(r"[^A-Za-z0-9_-]", "", attachment_id)[:12]
    candidates = [safe_name]
    if short_id:
        candidates.append(f"{stem}_{short_id}{suffix}")

    def _try_link(name: str) -> Path | None:
        candidate = dest_dir / name
        if resolved_dir not in candidate.resolve().parents:
            raise ValueError(f"Refusing to write attachment outside {dest_dir}: {safe_name!r}")
        try:
            os.link(tmp_path, candidate)
            return candidate
        except FileExistsError:
            return None

    for name in candidates:
        published = _try_link(name)
        if published is not None:
            with suppress(OSError):
                tmp_path.unlink()
            return published
    n = 1
    while True:
        published = _try_link(f"{stem}_{n}{suffix}")
        if published is not None:
            with suppress(OSError):
                tmp_path.unlink()
            return published
        n += 1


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
        if len(refs) > _MAX_REFERENCES_LENGTH:
            refs = [refs[0], *refs[-(_MAX_REFERENCES_LENGTH - 1) :]]
        return in_reply_ids, refs
    if "@" in in_reply_to:
        bare = _strip_angle_brackets(in_reply_to)
        return ([bare], [bare]) if bare else ([], [])
    return [], []


def _email_sort_key(raw: Mapping[str, Any]) -> str:
    return str(raw.get("receivedAt") or raw.get("sentAt") or "")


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
    if not text.strip() and has_attachments:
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
        filter_unknown: Callable[[Sequence[str]], list[str]] | None = None,
    ) -> None:
        self._config = config
        self._owns_client = http_client is None
        self._client = http_client or httpx2.AsyncClient(timeout=30.0, verify=config.verify_tls)
        self._is_known = is_known
        self._filter_unknown = filter_unknown
        self._session: JmapSession | None = None
        self._last_email_state: str | None = None
        self._thread_meta: OrderedDict[str, _ThreadMeta] = OrderedDict()
        self._recent_sent_ids: OrderedDict[str, None] = OrderedDict()
        self._closed = False
        self._close_event = asyncio.Event()
        self._sse_connected_once = False
        self._sse_healthy = False
        self._active_sse_response: httpx2.Response | None = None

    def set_known_check(self, fn: Callable[[str], bool] | None) -> None:
        """Register a fast predicate returning True for already-processed message IDs."""
        self._is_known = fn

    def set_unknown_filter(self, fn: Callable[[Sequence[str]], list[str]] | None) -> None:
        """Register a batched filter returning the subset of IDs not yet known locally."""
        self._filter_unknown = fn

    def _record_sent_id(self, email_id: str | None) -> None:
        if not email_id:
            return
        self._recent_sent_ids[email_id] = None
        self._recent_sent_ids.move_to_end(email_id)
        while len(self._recent_sent_ids) > _MAX_RECENT_SENT_IDS:
            self._recent_sent_ids.popitem(last=False)

    @property
    def name(self) -> str:
        return self._config.channel

    @property
    def self_address(self) -> str:
        if self._config.self_address:
            return extract_email_address(self._config.self_address)
        if self._session is not None and self._session.identity_email:
            return extract_email_address(self._session.identity_email)
        return extract_email_address(self._config.username)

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

    def _invalidate_session_if_needed(self, status_code: int) -> None:
        if status_code in _SESSION_INVALIDATE_STATUS_CODES:
            self._session = None

    def _advance_redirect_hop(
        self,
        origin_url: str,
        current_url: str,
        resp: httpx2.Response,
        strip_auth: bool,
    ) -> tuple[str, bool] | None:
        """Return ``(next_url, next_strip_auth)`` if *resp* is a redirect with Location, else ``None``."""
        if resp.status_code not in _REDIRECT_STATUS_CODES:
            return None
        location = resp.headers.get("location", "").strip()
        if not location:
            return None
        next_url = _resolve_redirect_url(current_url, location)
        next_strip = strip_auth or (not _is_same_origin(origin_url, next_url))
        return next_url, next_strip

    async def _request_once_following_redirects(
        self,
        method: str,
        url: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> tuple[httpx2.Response, str]:
        auth, auth_headers = self._request_auth()
        base_headers = dict(extra_headers) if extra_headers else {}
        origin_url = url
        current_url = url
        strip_auth = False

        for _ in range(_MAX_REDIRECTS + 1):
            hop_headers = base_headers if strip_auth else {**auth_headers, **base_headers}
            hop_auth = None if strip_auth else auth
            resp = await self._client.request(
                method,
                current_url,
                json=json_body,
                content=content,
                headers=hop_headers,
                auth=hop_auth,
                follow_redirects=False,
            )
            hop = self._advance_redirect_hop(origin_url, current_url, resp, strip_auth)
            if hop is None:
                return resp, current_url
            current_url, strip_auth = hop
        raise RuntimeError(f"Too many redirects ({_MAX_REDIRECTS}) requesting {url}")

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        extra_headers: Mapping[str, str] | None = None,
        follow_safe_redirects: bool = False,
    ) -> httpx2.Response:
        resp, _ = await self._request_with_retry_url(
            method,
            url,
            json_body=json_body,
            content=content,
            extra_headers=extra_headers,
            follow_safe_redirects=follow_safe_redirects,
        )
        return resp

    async def _request_with_retry_url(
        self,
        method: str,
        url: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        extra_headers: Mapping[str, str] | None = None,
        follow_safe_redirects: bool = False,
    ) -> tuple[httpx2.Response, str]:
        auth, auth_headers = self._request_auth()
        headers = {**auth_headers, **(dict(extra_headers) if extra_headers else {})}
        attempts = max(1, self._config.send_retry_attempts)
        last_attempt = attempts - 1
        for attempt in range(attempts):
            try:
                if follow_safe_redirects:
                    resp, final_url = await self._request_once_following_redirects(
                        method,
                        url,
                        json_body=json_body,
                        content=content,
                        extra_headers=extra_headers,
                    )
                else:
                    resp = await self._client.request(
                        method,
                        url,
                        json=json_body,
                        content=content,
                        headers=headers,
                        auth=auth,
                        follow_redirects=False,
                    )
                    final_url = url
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
            self._invalidate_session_if_needed(resp.status_code)
            resp.raise_for_status()
            return resp, final_url
        raise RuntimeError("unreachable retry loop termination")

    async def _jmap_call_once(
        self,
        session: JmapSession,
        method_calls: list[list[Any]],
        *,
        using: tuple[str, ...] = (JMAP_CORE_CAPABILITY, JMAP_MAIL_CAPABILITY),
    ) -> dict[str, Any]:
        payload = {"using": list(using), "methodCalls": method_calls}
        auth, auth_headers = self._request_auth()
        resp = await self._client.request(
            "POST",
            session.api_url,
            json=payload,
            headers=auth_headers,
            auth=auth,
            follow_redirects=False,
        )
        self._invalidate_session_if_needed(resp.status_code)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError("Invalid JMAP response: expected JSON object")
        return data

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
        resp, final_session_url = await self._request_with_retry_url(
            "GET",
            session_url,
            follow_safe_redirects=True,
        )
        data = resp.json()
        if not isinstance(data, Mapping):
            raise RuntimeError("Invalid JMAP session payload: expected JSON object")

        primary_accounts = data.get("primaryAccounts")
        if not isinstance(primary_accounts, Mapping):
            raise ValueError("JMAP session missing primaryAccounts")
        account_id = str(primary_accounts.get(JMAP_MAIL_CAPABILITY) or "").strip()
        if not account_id:
            raise ValueError(f"JMAP session missing primary account for {JMAP_MAIL_CAPABILITY}")

        api_url = _resolve_session_field_url(final_session_url, data.get("apiUrl"))
        upload_url = _resolve_session_field_url(final_session_url, data.get("uploadUrl"))
        download_url = _resolve_session_field_url(final_session_url, data.get("downloadUrl"))
        event_source_url = _resolve_session_field_url(final_session_url, data.get("eventSourceUrl"))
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
        if not email_ids:
            return []
        candidates = [mid for mid in email_ids if mid not in self._recent_sent_ids]
        if not candidates:
            return []
        if self._filter_unknown is not None:
            return await asyncio.to_thread(self._filter_unknown, candidates)
        if self._is_known is None:
            return candidates
        is_known = self._is_known
        known = await asyncio.to_thread(
            lambda ids, check=is_known: {mid for mid in ids if check(mid)},
            candidates,
        )
        return [mid for mid in candidates if mid not in known]

    async def _capture_email_state_if_unset(self, session: JmapSession) -> None:
        """Capture the account's current ``Email`` state even when inbox catch-up returns 0 IDs."""
        if self._last_email_state is not None:
            return
        try:
            resp = await self._jmap_call(
                session,
                [["Email/get", {"accountId": session.account_id, "ids": [], "properties": ["id"]}, "st"]],
            )
            name, body = _find_method_response(resp, "st")
            if name != "error" and body.get("state"):
                self._last_email_state = str(body["state"])
        except httpx2.HTTPError, RuntimeError, ValueError:
            logger.debug("Optional Email/get([]) state capture skipped", exc_info=True)

    async def _fetch_emails_by_ids(self, session: JmapSession, email_ids: list[str]) -> list[dict[str, Any]]:
        if not email_ids:
            return []
        collected: list[dict[str, Any]] = []
        for start in range(0, len(email_ids), _EMAIL_GET_CHUNK_SIZE):
            chunk = email_ids[start : start + _EMAIL_GET_CHUNK_SIZE]
            resp = await self._jmap_call(
                session,
                [
                    [
                        "Email/get",
                        {
                            "accountId": session.account_id,
                            "ids": chunk,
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
            raw_state = body.get("state")
            if raw_state:
                self._last_email_state = str(raw_state)
            raw_list = body.get("list")
            if not isinstance(raw_list, list):
                continue
            chunk_items = [item for item in raw_list if isinstance(item, dict)]
            for item in chunk_items:
                self._cache_thread_meta(str(item.get("id") or ""), item)
            collected.extend(chunk_items)
        return collected

    async def _query_unseen_inbox_ids(
        self,
        session: JmapSession,
        inbox_id: str,
        *,
        position: int = 0,
        limit: int | None = None,
    ) -> tuple[list[str], int | None]:
        page_limit = limit if limit is not None else self._config.catchup_page_size
        resp = await self._jmap_call(
            session,
            [
                [
                    "Email/query",
                    {
                        "accountId": session.account_id,
                        "filter": {"inMailbox": inbox_id, "notKeyword": "$seen"},
                        "sort": [{"property": "receivedAt", "isAscending": False}],
                        "position": position,
                        "limit": page_limit,
                        "calculateTotal": True,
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
        return ids, total

    async def _query_all_unknown_unseen_inbox_ids(
        self,
        session: JmapSession,
        inbox_id: str,
    ) -> list[str]:
        candidate_ids: list[str] = []
        seen_ids: set[str] = set()
        page_size = max(1, self._config.catchup_page_size)
        for page_idx in range(MAX_CATCHUP_PAGES):
            position = page_idx * page_size
            page_ids, total = await self._query_unseen_inbox_ids(
                session,
                inbox_id,
                position=position,
                limit=page_size,
            )
            deduped = _dedupe_strings([mid for mid in page_ids if mid not in seen_ids])
            seen_ids.update(deduped)
            unknown_ids = await self._filter_unknown_ids(deduped)
            candidate_ids.extend(unknown_ids)
            if len(page_ids) < page_size:
                break
            if total is not None and position + len(page_ids) >= total:
                break
        return candidate_ids

    async def _dispatch_emails(
        self,
        session: JmapSession,
        raw_emails: list[dict[str, Any]],
        on_message: MessageHandler,
    ) -> int:
        count = 0
        ordered = sorted(raw_emails, key=_email_sort_key)
        for item in ordered:
            msg = parse_jmap_email(
                item,
                channel=self.name,
                junk_mailbox_ids=session.junk_mailbox_ids,
            )
            await on_message(msg)
            count += 1
        return count

    async def catch_up(self, on_message: MessageHandler) -> int:
        """Query unseen inbox messages (newest-first, paginated) and dispatch oldest-first."""
        session = await self._ensure_session()
        inbox_id = session.mailboxes_by_role.get("inbox")
        if not inbox_id:
            logger.warning("JMAP account %s has no mailbox with role 'inbox'", session.account_id)
            return 0

        candidate_ids = await self._query_all_unknown_unseen_inbox_ids(session, inbox_id)
        if not candidate_ids:
            await self._capture_email_state_if_unset(session)
            return 0
        raw_emails = await self._fetch_emails_by_ids(session, candidate_ids)
        return await self._dispatch_emails(session, raw_emails, on_message)

    def _is_unseen_inbox_email(self, raw: Mapping[str, Any], inbox_id: str) -> bool:
        mailbox_ids = raw.get("mailboxIds")
        if not isinstance(mailbox_ids, Mapping) or not mailbox_ids.get(inbox_id):
            return False
        keywords = raw.get("keywords")
        return not (isinstance(keywords, Mapping) and keywords.get("$seen"))

    def _is_self_sent_header(self, raw: Mapping[str, Any]) -> bool:
        sender, _ = _extract_first_address(raw.get("from"))
        self_addr = self.self_address
        return bool(self_addr and sender and sender == self_addr)

    @staticmethod
    def _find_optional_method_response(
        payload: Mapping[str, Any],
        call_id: str,
    ) -> tuple[str, Mapping[str, Any]] | None:
        responses = payload.get("methodResponses")
        if not isinstance(responses, list):
            return None
        for entry in responses:
            if isinstance(entry, list) and len(entry) >= 3 and entry[2] == call_id and isinstance(entry[1], Mapping):
                return str(entry[0]), entry[1]
        return None

    def _collect_pipelined_headers(
        self,
        resp: Mapping[str, Any],
        target: dict[str, dict[str, Any]],
    ) -> None:
        for hdr_cid in ("hdr_c", "hdr_u"):
            hdr_resp = self._find_optional_method_response(resp, hdr_cid)
            if hdr_resp is None or hdr_resp[0] == "error":
                continue
            raw_list = hdr_resp[1].get("list")
            if not isinstance(raw_list, list):
                continue
            for item in raw_list:
                if isinstance(item, dict) and item.get("id"):
                    target[str(item["id"])] = item

    async def _fetch_changes_since(
        self,
        session: JmapSession,
        since_state: str,
        inbox_id: str,
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        cursor = since_state
        collected_ids: list[str] = []
        pipelined_headers: dict[str, dict[str, Any]] = {}
        latest_state: str | None = None

        for _ in range(_MAX_CHANGES_PAGES):
            resp = await self._jmap_call(
                session,
                [
                    [
                        "Email/changes",
                        {"accountId": session.account_id, "sinceState": cursor, "maxChanges": 50},
                        "ch",
                    ],
                    [
                        "Email/get",
                        {
                            "accountId": session.account_id,
                            "#ids": {"resultOf": "ch", "name": "Email/changes", "path": "/created"},
                            "properties": list(_LIGHTWEIGHT_HEADER_PROPERTIES),
                        },
                        "hdr_c",
                    ],
                    [
                        "Email/get",
                        {
                            "accountId": session.account_id,
                            "#ids": {"resultOf": "ch", "name": "Email/changes", "path": "/updated"},
                            "properties": list(_LIGHTWEIGHT_HEADER_PROPERTIES),
                        },
                        "hdr_u",
                    ],
                ],
            )
            name, body = _find_method_response(resp, "ch")
            if name == "error":
                return None, None
            raw_new_state = body.get("newState")
            new_state = str(raw_new_state) if raw_new_state else None
            if new_state:
                latest_state = new_state
            raw_created = body.get("created")
            raw_updated = body.get("updated")
            if isinstance(raw_created, list):
                collected_ids.extend(str(x) for x in raw_created if x)
            if isinstance(raw_updated, list):
                collected_ids.extend(str(x) for x in raw_updated if x)
            self._collect_pipelined_headers(resp, pipelined_headers)
            if not body.get("hasMoreChanges") or not new_state or new_state == cursor:
                break
            cursor = new_state

        unknown_ids = await self._filter_unknown_ids(_dedupe_strings(collected_ids))
        if not unknown_ids:
            return [], latest_state
        if pipelined_headers:
            unknown_ids = [
                mid
                for mid in unknown_ids
                if mid not in pipelined_headers
                or (
                    self._is_unseen_inbox_email(pipelined_headers[mid], inbox_id)
                    and not self._is_self_sent_header(pipelined_headers[mid])
                )
            ]
            if not unknown_ids:
                return [], latest_state
        emails = await self._fetch_emails_by_ids(session, unknown_ids)
        filtered = [item for item in emails if self._is_unseen_inbox_email(item, inbox_id)]
        return filtered, latest_state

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

        prev_state = self._last_email_state
        unknown_ids = await self._query_all_unknown_unseen_inbox_ids(session, inbox_id)
        emails = await self._fetch_emails_by_ids(session, unknown_ids)
        if self._last_email_state == prev_state:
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
            self._invalidate_session_if_needed(resp.status_code)
            resp.raise_for_status()
            self._sse_connected_once = True
            async for sse in httpx2.EventSource(resp):
                if self._closed:
                    return
                self._sse_healthy = True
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

    async def _sleep_or_close(self, delay: float) -> bool:
        if self._closed:
            return True
        try:
            await asyncio.wait_for(self._close_event.wait(), timeout=delay)
            return True
        except TimeoutError:
            return False

    async def start(self, on_message: MessageHandler) -> None:
        """Listen to JMAP SSE state changes and reconnect with backoff until closed."""
        backoff = self._config.reconnect_base_s
        self._sse_connected_once = False

        while not self._closed:
            self._sse_healthy = False
            try:
                session = await self._ensure_session()
                if not session.event_source_url:
                    raise ValueError("JMAP session missing eventSourceUrl")
                if self._sse_connected_once:
                    await self.catch_up(on_message)
                await self._consume_sse_stream(session, on_message)
            except asyncio.CancelledError:
                raise
            except (httpx2.HTTPError, OSError, ValueError, RuntimeError) as exc:
                if self._closed:
                    return
                if self._sse_healthy:
                    backoff = self._config.reconnect_base_s
                delay = backoff * random.uniform(0.75, 1.25)
                logger.warning("JMAP SSE disconnected (%s); reconnecting in %.2fs", exc, delay)
                await self._close_active_sse()
                if await self._sleep_or_close(delay):
                    return
                backoff = min(backoff * 2, self._config.reconnect_max_s)
                continue
            finally:
                await self._close_active_sse()

            if self._closed:
                return
            if self._sse_healthy:
                backoff = self._config.reconnect_base_s
            delay = backoff * random.uniform(0.75, 1.25)
            if await self._sleep_or_close(delay):
                return
            backoff = min(backoff * 2, self._config.reconnect_max_s)

    async def _upload_attachment(
        self, session: JmapSession, att: OutboundAttachment
    ) -> tuple[dict[str, str] | None, str | None]:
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
        if not attachments:
            return [], []
        results = await asyncio.gather(*(self._upload_attachment(session, att) for att in attachments))
        uploaded: list[dict[str, str]] = []
        skipped_notes: list[str] = []
        for blob_ref, note in results:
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

    async def _destroy_orphan_draft(self, session: JmapSession, draft_id: str) -> None:
        try:
            await self._jmap_call_once(
                session,
                [["Email/set", {"accountId": session.account_id, "destroy": [draft_id]}, "cleanup"]],
            )
        except (httpx2.HTTPError, RuntimeError, ValueError) as exc:
            logger.warning("Failed to destroy orphan JMAP draft %s: %s", draft_id, exc)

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

        from_addr = extract_email_address(self.self_address)
        to_addr = extract_email_address(recipient)
        if not to_addr:
            raise ValueError("Cannot send JMAP email without a recipient email address")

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
            "from": [{"email": from_addr}],
            "to": [{"email": to_addr}],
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

        resp = await self._jmap_call_once(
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

        created_id: str | None = None
        created_tid: str | None = None
        created = email_res.get("created")
        if isinstance(created, Mapping) and isinstance(created.get("draft"), Mapping):
            draft = created["draft"]
            raw_id = draft.get("id")
            raw_tid = draft.get("threadId")
            created_id = str(raw_id) if raw_id else None
            created_tid = str(raw_tid) if raw_tid else None

        sub_name, sub_res = _find_method_response(resp, "1")
        if sub_name == "error" or sub_res.get("notCreated"):
            if created_id:
                await self._destroy_orphan_draft(session, created_id)
            raise RuntimeError(f"JMAP EmailSubmission/set failed: {sub_res}")

        self._record_sent_id(created_id)
        return created_id, created_tid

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

    async def set_keywords(self, message_id: str, keywords: Mapping[str, bool | None]) -> None:
        """Best-effort patch JMAP keywords on *message_id* (``True`` to add, ``None`` to remove)."""
        if not message_id or not keywords:
            return
        patch = {f"keywords/{kw}": val for kw, val in keywords.items()}
        try:
            session = await self._ensure_session()
            await self._jmap_call(
                session,
                [
                    [
                        "Email/set",
                        {
                            "accountId": session.account_id,
                            "update": {message_id: patch},
                        },
                        "kw",
                    ]
                ],
            )
        except (httpx2.HTTPError, RuntimeError, ValueError) as exc:
            logger.debug("Failed to patch JMAP keywords on %s: %s", message_id, exc)

    async def mark_processed(self, message: InboundMessage) -> None:
        """Best-effort set ``$seen`` keyword on the remote JMAP message."""
        await self.set_keywords(message.message_id, {"$seen": True})

    async def _stream_bounded_to_tempfile(
        self,
        resp: httpx2.Response,
        dest_dir: Path,
        label: str,
    ) -> Path | None:
        limit = self._config.max_inbound_attachment_bytes
        raw_cl = resp.headers.get("content-length", "").strip()
        if raw_cl.isdigit() and int(raw_cl) > limit:
            logger.warning(
                "Skipping oversized inbound attachment %s (Content-Length %s exceeds %d bytes)",
                label,
                raw_cl,
                limit,
            )
            return None
        dest_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".jmap_dl_", dir=str(dest_dir))
        tmp_path = Path(tmp_name)
        total = 0
        try:
            try:
                os.fchmod(fd, 0o600)
                fh = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise
            buf = bytearray()
            with fh:
                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > limit:
                        logger.warning(
                            "Skipping oversized inbound attachment %s (exceeds %d bytes)",
                            label,
                            limit,
                        )
                        buf.clear()
                        fh.close()
                        tmp_path.unlink(missing_ok=True)
                        return None
                    if not buf and len(chunk) >= _DOWNLOAD_FLUSH_BYTES:
                        await asyncio.to_thread(fh.write, chunk)
                        continue
                    buf.extend(chunk)
                    if len(buf) >= _DOWNLOAD_FLUSH_BYTES:
                        await asyncio.to_thread(fh.write, buf)
                        buf.clear()
                if buf:
                    await asyncio.to_thread(fh.write, buf)
                    buf.clear()
            return tmp_path
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    async def _download_with_safe_redirects(self, url: str, dest_dir: Path, safe_name: str) -> Path | None:
        auth, auth_headers = self._request_auth()
        origin_url = url
        current_url = url
        strip_auth = False

        for _ in range(_MAX_REDIRECTS + 1):
            hop_headers = {} if strip_auth else dict(auth_headers)
            hop_auth = None if strip_auth else auth
            async with self._client.stream(
                "GET",
                current_url,
                headers=hop_headers,
                auth=hop_auth,
                follow_redirects=False,
            ) as resp:
                hop = self._advance_redirect_hop(origin_url, current_url, resp, strip_auth)
                if hop is not None:
                    current_url, strip_auth = hop
                    continue
                self._invalidate_session_if_needed(resp.status_code)
                resp.raise_for_status()
                return await self._stream_bounded_to_tempfile(resp, dest_dir, safe_name)
        raise RuntimeError(f"Too many redirects ({_MAX_REDIRECTS}) downloading {safe_name!r}")

    async def download_attachment(
        self,
        message: InboundMessage,
        attachment: InboundAttachment,
        dest_dir: Path,
    ) -> Path | None:
        """Download a JMAP blob attachment into *dest_dir* with size and path safety checks."""
        safe_name = sanitize_filename(attachment.filename)
        if attachment.size is not None and attachment.size > self._config.max_inbound_attachment_bytes:
            logger.warning(
                "Skipping oversized inbound attachment %s (%d bytes exceeds %d bytes)",
                safe_name,
                attachment.size,
                self._config.max_inbound_attachment_bytes,
            )
            return None
        tmp_path: Path | None = None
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
            tmp_path = await self._download_with_safe_redirects(url, dest_dir, safe_name)
        except (httpx2.HTTPError, RuntimeError, ValueError) as exc:
            logger.warning("Failed to download JMAP attachment %s: %s", safe_name, exc)
            return None
        if tmp_path is None:
            return None
        try:
            return await asyncio.to_thread(
                _publish_temp_file_unique, tmp_path, dest_dir, safe_name, attachment.attachment_id
            )
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    async def close(self) -> None:
        """Stop SSE listening and release HTTP client resources."""
        self._closed = True
        self._close_event.set()
        await self._close_active_sse()
        if self._owns_client:
            await self._client.aclose()
