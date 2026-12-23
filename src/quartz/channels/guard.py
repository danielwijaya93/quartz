"""Security, authentication, loop-prevention, and rate-limit guards for channels."""

from __future__ import annotations

import dataclasses
import enum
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
_ABORT_COMMANDS = frozenset({"stop", "cancel", "abort", "/stop", "/cancel"})
_SIGNATURE_DELIMITERS = frozenset({"--", "—", "___"})
_MOBILE_FOOTER_PREFIXES = ("sent from my ", "get outlook for ")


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


class InboundGuard:
    """Policy engine enforcing sender allowlists, auth checks, loop protection, and rate limits."""

    def __init__(
        self,
        *,
        self_address: str,
        allowlist: Iterable[str],
        require_auth: bool = True,
        max_replies_per_hour: int = 10,
    ) -> None:
        self.self_address = extract_email_address(self_address)
        self.allowlist = frozenset(extract_email_address(addr) for addr in allowlist if str(addr).strip())
        self.require_auth = require_auth
        self.max_replies_per_hour = max_replies_per_hour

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
        if self.require_auth and not msg.is_authenticated:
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
        """Evaluate whether sending another reply stays within the hourly thread limit."""
        if recent_count >= self.max_replies_per_hour:
            return GuardDecision(
                GuardAction.RATE_LIMITED,
                f"outbound limit reached ({recent_count}/{self.max_replies_per_hour} per hour)",
            )
        return GuardDecision(GuardAction.ALLOW, "within rate limit")

    def classify_mid_turn(self, text: str) -> ControlIntent:
        """Classify a mid-turn follow-up message as an abort command or normal steering."""
        body_lines: list[str] = []
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            lowered = stripped.lower()
            if stripped in _SIGNATURE_DELIMITERS or lowered.startswith(_MOBILE_FOOTER_PREFIXES):
                break
            if stripped:
                body_lines.append(stripped)
        if len(body_lines) == 1:
            normalized = body_lines[0].lower().rstrip(".!")
            if normalized in _ABORT_COMMANDS:
                return ControlIntent.ABORT
        return ControlIntent.NORMAL
