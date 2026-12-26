"""Security, authentication, loop-prevention, and rate-limit guards for channels."""

from __future__ import annotations

import dataclasses
import enum
import re
from collections.abc import Iterable
from email.utils import getaddresses

from quartz.channels.format import extract_email_address
from quartz.channels.types import InboundMessage

__all__ = ["ControlIntent", "GuardAction", "GuardDecision", "InboundGuard"]

_AUTO_PRECEDENCE = frozenset({"bulk", "junk", "auto_reply", "list"})
_AUTO_SENDER_PREFIXES = (
    "mailer-daemon@",
    "postmaster@",
    "noreply@",
    "no-reply@",
    "bounce@",
    "donotreply@",
    "do-not-reply@",
)
_ABORT_COMMANDS = frozenset({"stop", "cancel", "abort", "/stop", "/cancel", "/abort"})
_SIGNATURE_DELIMITERS = frozenset({"--", "—", "___"})
_MOBILE_FOOTER_PREFIXES = ("sent from my ", "get outlook for ", "sent using ", "sent with ")
_QUOTE_ATTR_RE = re.compile(r"^on\b.+\bwrote:$", re.IGNORECASE)
_QUOTE_SEP_RE = re.compile(r"^(?:-{2,}\s*original message\s*-{2,}|_{10,})$", re.IGNORECASE)
_QUOTE_HEADER_RE = re.compile(r"^(?:from|sent|date|subject|to):\s+\S", re.IGNORECASE)


class GuardAction(enum.Enum):
    """Outcome of checking an inbound message or outbound send against policy."""

    ALLOW = "allow"
    IGNORE_SELF = "ignore_self"
    IGNORE_AUTO = "ignore_auto"
    REJECT_UNAUTHENTICATED = "reject_unauthenticated"
    REJECT_SPAM = "reject_spam"
    REJECT_UNTRUSTED = "reject_untrusted"
    RATE_LIMITED = "rate_limited"


@dataclasses.dataclass(frozen=True, slots=True)
class GuardDecision:
    """Decision returned by `InboundGuard`."""

    action: GuardAction
    reason: str

    @property
    def allowed(self) -> bool:
        """Return True only when the action permits processing or sending."""
        return self.action is GuardAction.ALLOW


class ControlIntent(enum.Enum):
    """Intent classification for a message arriving while a turn is already running."""

    NORMAL = "normal"
    ABORT = "abort"


def _domain_of(address: str) -> str:
    # Accepts a bare domain ("example.internal"), a plain address
    # ("user@example.internal"), or a display form ("User <u@example.internal>").
    raw = str(address).strip()
    addr = extract_email_address(raw) if "@" in raw else raw.lower()
    addr = addr.strip().lower().strip("@")
    return addr.rsplit("@", 1)[-1] if "@" in addr else addr


def _header_value(headers: dict[str, str], name: str) -> str | None:
    target = name.lower()
    for key, val in headers.items():
        if key.lower() == target:
            return str(val).strip().lower()
    return None


def _is_auto_message(sender: str, headers: dict[str, str]) -> str | None:
    if not sender:
        return "empty sender address"
    if sender.startswith(_AUTO_SENDER_PREFIXES):
        return f"automated sender: {sender}"
    auto_submitted = _header_value(headers, "auto-submitted")
    if auto_submitted is not None and auto_submitted != "no":
        return f"Auto-Submitted header: {auto_submitted}"
    precedence = _header_value(headers, "precedence")
    if precedence in _AUTO_PRECEDENCE:
        return f"Precedence header: {precedence}"
    x_autoreply = _header_value(headers, "x-autoreply")
    if x_autoreply is not None and x_autoreply not in ("", "no", "false", "0"):
        return f"X-Autoreply header: {x_autoreply}"
    x_suppress = _header_value(headers, "x-auto-response-suppress")
    if x_suppress and x_suppress != "none":
        return f"X-Auto-Response-Suppress header: {x_suppress}"
    list_id = _header_value(headers, "list-id")
    if list_id:
        return f"List-Id header: {list_id}"
    return None


DEFAULT_RATE_LIMIT_REPLIES = 10
DEFAULT_RATE_LIMIT_WINDOW_S = 300.0  # 5 minutes


def format_rate_limit_window(window_s: float) -> str:
    """Format a rate-limit window duration concisely (e.g. '5m', '1h', '90s')."""
    secs = max(1, round(window_s))
    if secs % 3600 == 0:
        return f"{secs // 3600}h"
    if secs % 60 == 0:
        return f"{secs // 60}m"
    return f"{secs}s"


class InboundGuard:
    """Policy engine enforcing sender allowlists, auth checks, loop protection, and rate limits."""

    def __init__(
        self,
        *,
        self_address: str,
        allowlist: Iterable[str],
        require_auth: bool = True,
        max_replies_per_window: int | None = None,
        rate_limit_window_s: float = DEFAULT_RATE_LIMIT_WINDOW_S,
        max_replies_per_hour: int | None = None,
        internal_domains: Iterable[str] = (),
    ) -> None:
        self.self_address = extract_email_address(self_address)
        self.allowlist = frozenset(extract_email_address(addr) for addr in allowlist if str(addr).strip())
        self.require_auth = require_auth
        limit = (
            max_replies_per_window
            if max_replies_per_window is not None
            else (max_replies_per_hour if max_replies_per_hour is not None else DEFAULT_RATE_LIMIT_REPLIES)
        )
        self.max_replies_per_window = int(limit)
        self.rate_limit_window_s = max(1.0, float(rate_limit_window_s))
        # Backward-compatible alias for callers still referencing `max_replies_per_hour`.
        self.max_replies_per_hour = self.max_replies_per_window
        # Domains whose locally submitted mail legitimately carries no
        # Authentication-Results header at all. This is an *explicit*
        # operator-trusted exception, not a default: it only waives the
        # header check for allowlisted senders on these domains when the
        # header is entirely absent (see _is_internal_exception).
        self.internal_domains = frozenset(_domain_of(addr) for addr in internal_domains if _domain_of(addr))

    def _is_internal_exception(self, msg: InboundMessage, sender: str) -> bool:
        """True only for allowlisted-domain mail with no auth header at all.

        Any Authentication-Results header that is present but yielded no
        positive pass (fail, softfail, or none/neutral only) is positive
        evidence of unauthenticated origin and is never excused here.
        The sender allowlist is still enforced by the caller afterwards.
        """
        if not self.internal_domains:
            return False
        if _header_value(msg.headers, "authentication-results"):
            return False
        return _domain_of(sender) in self.internal_domains

    def check_inbound(self, msg: InboundMessage) -> GuardDecision:
        """Evaluate whether *msg* should be processed by the gateway."""
        sender = extract_email_address(msg.sender)
        if self.self_address and sender == self.self_address:
            return GuardDecision(GuardAction.IGNORE_SELF, "message sent by self")
        auto_reason = _is_auto_message(sender, msg.headers)
        if auto_reason is not None:
            return GuardDecision(GuardAction.IGNORE_AUTO, auto_reason)
        if msg.is_spam:
            return GuardDecision(GuardAction.REJECT_SPAM, "marked as spam by provider")
        if self.require_auth and not msg.is_authenticated and not self._is_internal_exception(msg, sender):
            return GuardDecision(GuardAction.REJECT_UNAUTHENTICATED, "sender failed authentication")
        if sender not in self.allowlist:
            return GuardDecision(GuardAction.REJECT_UNTRUSTED, f"sender not in allowlist: {sender}")
        reply_to = _header_value(msg.headers, "reply-to")
        if reply_to:
            for _name, addr in getaddresses([reply_to]):
                reply_to_addr = extract_email_address(addr)
                if reply_to_addr and reply_to_addr not in self.allowlist:
                    return GuardDecision(
                        GuardAction.REJECT_UNTRUSTED,
                        f"Reply-To header not in allowlist: {reply_to_addr}",
                    )
        return GuardDecision(GuardAction.ALLOW, "allowed")

    def check_outbound_rate(self, recent_count: int) -> GuardDecision:
        """Evaluate whether sending another reply stays within the rolling burst limit."""
        if recent_count >= self.max_replies_per_window:
            win = format_rate_limit_window(self.rate_limit_window_s)
            return GuardDecision(
                GuardAction.RATE_LIMITED,
                f"outbound limit reached ({recent_count}/{self.max_replies_per_window} per {win})",
            )
        return GuardDecision(GuardAction.ALLOW, "within rate limit")

    def classify_mid_turn(self, text: str) -> ControlIntent:
        """Classify a mid-turn follow-up message as an abort command or normal steering."""
        body_lines: list[str] = []
        saw_blank_after_body = False
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            lowered = stripped.lower()
            if stripped in _SIGNATURE_DELIMITERS or lowered.startswith(_MOBILE_FOOTER_PREFIXES):
                break
            if not stripped:
                if body_lines:
                    saw_blank_after_body = True
                continue
            if body_lines and (
                stripped.startswith(">")
                or _QUOTE_ATTR_RE.match(stripped)
                or _QUOTE_SEP_RE.match(stripped)
                or (saw_blank_after_body and _QUOTE_HEADER_RE.match(stripped))
            ):
                break
            body_lines.append(stripped)
        if len(body_lines) == 1:
            normalized = body_lines[0].lower().rstrip(".!")
            if normalized in _ABORT_COMMANDS:
                return ControlIntent.ABORT
        return ControlIntent.NORMAL
