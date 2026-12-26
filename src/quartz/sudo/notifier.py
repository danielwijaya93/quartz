"""Outbound-only wake-up notifier for ``quartz-sudo-web``.

Sends a one-way notification ("Approval needed" + clickable Tailscale HTTPS link).
Never reads incoming mail or holds approval power.
Supports:
- ``jmap``: Stalwart / RFC 8621 JMAP over loopback HTTP(S) using Python stdlib.
- ``smtp``: Standard SMTP/SMTPS/STARTTLS using ``smtplib``.
- ``webhook``: Generic JSON POST (ntfy, Telegram Bot API, Pushover, Discord).
- ``none``: Log only (for testing).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import smtplib
import ssl
import threading
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from typing import Any

log = logging.getLogger("quartz.sudo.notifier")

_JMAP_CACHE_TTL_S = 300.0
_jmap_cache_lock = threading.Lock()
_jmap_cache: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}


def clear_jmap_cache() -> None:
    """Clear cached JMAP session/identity/mailbox metadata."""
    with _jmap_cache_lock:
        _jmap_cache.clear()


def _load_secret(cfg: dict[str, Any], key: str = "password", file_key: str = "password_file") -> str:
    if cfg.get(file_key):
        return Path(str(cfg[file_key])).read_text(encoding="utf-8").strip()
    return str(cfg.get(key, ""))


def _format_wakeup_body(event: dict[str, Any]) -> tuple[str, str]:
    req_id = str(event.get("request_id", ""))
    short_id = req_id[:8]
    reason = str(event.get("reason", ""))
    binary = str(event.get("binary", ""))
    url = str(event.get("url", ""))
    expires_in = int(event.get("expires_in", 240))

    subject = f"[quartz-sudo] Approval needed ({short_id})"
    body = (
        f"A privileged command is waiting for your biometric approval.\n\n"
        f"Approve or Deny:\n{url}\n\n"
        f"Summary (verify full command on the link above):\n"
        f"  Request ID: {req_id}\n"
        f"  Binary:     {binary}\n"
        f"  Reason (agent-supplied, unverified): {reason}\n"
        f"  Expires in: {expires_in}s\n"
    )
    return subject, body


def _discover_jmap_meta(base_url: str, username: str, headers: dict[str, str]) -> dict[str, Any]:
    session_url = f"{base_url}/.well-known/jmap"
    req = urllib.request.Request(session_url, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        session = json.loads(resp.read(262_144).decode("utf-8"))

    api_url = str(session.get("apiUrl") or f"{base_url}/jmap")
    account_id = str(session["primaryAccounts"]["urn:ietf:params:jmap:mail"])

    lookup_req = urllib.request.Request(
        api_url,
        data=json.dumps(
            {
                "using": [
                    "urn:ietf:params:jmap:core",
                    "urn:ietf:params:jmap:mail",
                    "urn:ietf:params:jmap:submission",
                ],
                "methodCalls": [
                    ["Identity/get", {"accountId": account_id}, "id0"],
                    ["Mailbox/get", {"accountId": account_id}, "mb0"],
                ],
            }
        ).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(lookup_req, timeout=15) as resp:
        lookup = json.loads(resp.read(262_144).decode("utf-8"))

    responses = lookup.get("methodResponses", [])
    if len(responses) < 2 or responses[0][0] == "error" or responses[1][0] == "error":
        raise RuntimeError(f"JMAP identity/mailbox lookup failed: {lookup}")
    identities = responses[0][1].get("list", [])
    mailboxes = responses[1][1].get("list", [])
    identity_id = next(
        (i["id"] for i in identities if i.get("email", "").lower() == username.lower()),
        identities[0]["id"] if identities else None,
    )
    sent_id = next((m["id"] for m in mailboxes if m.get("role") == "sent"), None)
    drafts_id = next((m["id"] for m in mailboxes if m.get("role") == "drafts"), sent_id)
    if not identity_id or not drafts_id:
        raise RuntimeError("Could not resolve JMAP identity or drafts/sent mailbox")
    return {
        "api_url": api_url,
        "account_id": account_id,
        "identity_id": identity_id,
        "drafts_id": drafts_id,
        "sent_id": sent_id,
    }


def _get_cached_jmap_meta(
    base_url: str,
    username: str,
    password: str,
    headers: dict[str, str],
) -> tuple[tuple[str, str, str], dict[str, Any], bool]:
    pw_digest = hashlib.sha256(password.encode("utf-8")).hexdigest()[:16]
    cache_key = (base_url, username, pw_digest)
    now = time.monotonic()
    with _jmap_cache_lock:
        cached = _jmap_cache.get(cache_key)
        if cached is not None and now < cached[0]:
            return cache_key, cached[1], True
    meta = _discover_jmap_meta(base_url, username, headers)
    with _jmap_cache_lock:
        _jmap_cache[cache_key] = (time.monotonic() + _JMAP_CACHE_TTL_S, meta)
    return cache_key, meta, False


def _post_jmap_send(
    meta: dict[str, Any],
    *,
    username: str,
    to_addr: str,
    subject: str,
    body: str,
    headers: dict[str, str],
) -> None:
    account_id = meta["account_id"]
    identity_id = meta["identity_id"]
    drafts_id = meta["drafts_id"]
    sent_id = meta["sent_id"]

    send_payload = {
        "using": [
            "urn:ietf:params:jmap:core",
            "urn:ietf:params:jmap:mail",
            "urn:ietf:params:jmap:submission",
        ],
        "methodCalls": [
            [
                "Email/set",
                {
                    "accountId": account_id,
                    "create": {
                        "draft1": {
                            "mailboxIds": {drafts_id: True},
                            "from": [{"email": username}],
                            "to": [{"email": to_addr}],
                            "subject": subject,
                            "bodyValues": {"body": {"value": body}},
                            "textBody": [{"partId": "body", "type": "text/plain"}],
                        }
                    },
                },
                "e0",
            ],
            [
                "EmailSubmission/set",
                {
                    "accountId": account_id,
                    "create": {
                        "sub1": {
                            "identityId": identity_id,
                            "emailId": "#draft1",
                            "envelope": {
                                "mailFrom": {"email": username},
                                "rcptTo": [{"email": to_addr}],
                            },
                        }
                    },
                    **(
                        {
                            "onSuccessUpdateEmail": {
                                "#sub1": {f"mailboxIds/{drafts_id}": None, f"mailboxIds/{sent_id}": True}
                            }
                        }
                        if sent_id and sent_id != drafts_id
                        else {}
                    ),
                },
                "s0",
            ],
        ],
    }
    send_req = urllib.request.Request(
        meta["api_url"],
        data=json.dumps(send_payload).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(send_req, timeout=15) as resp:
        result = json.loads(resp.read(262_144).decode("utf-8"))
    for name, payload, _cid in result.get("methodResponses", []):
        if name == "error" or payload.get("notCreated"):
            raise RuntimeError(f"JMAP send failed: {result}")


def _send_jmap(cfg: dict[str, Any], subject: str, body: str) -> None:
    base_url = str(cfg["jmap_url"]).rstrip("/")
    username = str(cfg["from_addr"])
    to_addr = str(cfg["to_addr"])
    password = _load_secret(cfg)

    auth_raw = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    headers = {"Authorization": f"Basic {auth_raw}"}

    cache_key, meta, from_cache = _get_cached_jmap_meta(base_url, username, password, headers)
    try:
        _post_jmap_send(meta, username=username, to_addr=to_addr, subject=subject, body=body, headers=headers)
    except (urllib.error.HTTPError, urllib.error.URLError, RuntimeError) as _exc:
        with _jmap_cache_lock:
            _jmap_cache.pop(cache_key, None)
        if not from_cache:
            raise
        fresh_meta = _discover_jmap_meta(base_url, username, headers)
        with _jmap_cache_lock:
            _jmap_cache[cache_key] = (time.monotonic() + _JMAP_CACHE_TTL_S, fresh_meta)
        _post_jmap_send(fresh_meta, username=username, to_addr=to_addr, subject=subject, body=body, headers=headers)


def _send_smtp(cfg: dict[str, Any], subject: str, body: str) -> None:
    host = str(cfg["smtp_host"])
    port = int(cfg.get("smtp_port", 465))
    use_ssl = bool(cfg.get("use_ssl", port == 465))
    use_starttls = bool(cfg.get("use_starttls", port == 587))
    username = str(cfg.get("username") or cfg["from_addr"])
    password = _load_secret(cfg)

    msg = EmailMessage()
    msg["From"] = str(cfg["from_addr"])
    msg["To"] = str(cfg["to_addr"])
    msg["Subject"] = subject
    msg.set_content(body)

    ctx = ssl.create_default_context()
    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=15, context=ctx) as server:
            if password:
                server.login(username, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as server:
            if use_starttls:
                server.starttls(context=ctx)
            if password:
                server.login(username, password)
            server.send_message(msg)


def _send_webhook(cfg: dict[str, Any], subject: str, body: str, event: dict[str, Any]) -> None:
    url = str(cfg["webhook_url"])
    headers = {"Content-Type": "application/json", **dict(cfg.get("headers", {}))}
    payload = {"title": subject, "message": body, "url": event.get("url", ""), "event": event}
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Webhook returned HTTP {resp.status}")


def send_wakeup(notify_cfg: dict[str, Any], event: dict[str, Any]) -> None:
    """Dispatch a wake-up notification according to ``notify_cfg``."""
    kind = str(notify_cfg.get("type", "none")).lower()
    subject, body = _format_wakeup_body(event)
    if kind == "none":
        log.info("Wake-up notification (type=none): %s -> %s", subject, event.get("url"))
        return
    if kind == "jmap":
        _send_jmap(notify_cfg, subject, body)
        log.info("Sent JMAP wake-up email for %s", event.get("request_id"))
        return
    if kind == "smtp":
        _send_smtp(notify_cfg, subject, body)
        log.info("Sent SMTP wake-up email for %s", event.get("request_id"))
        return
    if kind == "webhook":
        _send_webhook(notify_cfg, subject, body, event)
        log.info("Sent webhook wake-up for %s", event.get("request_id"))
        return
    raise ValueError(f"Unsupported notifier type: {kind!r}")
