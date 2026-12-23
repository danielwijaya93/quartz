"""Security, authentication, loop-prevention, and rate-limit guards for channels."""

from __future__ import annotations

import dataclasses
import enum
from collections.abc import Iterable

from quartz.channels.format import extract_email_address
from quartz.channels.types import InboundMessage

__all__ = ["ControlIntent", "GuardAction", "GuardDecision", "InboundGuard"]

_AUTO_PRECEDENCE = frozenset({"bulk", "junk", "auto_reply", "list"})
_AUTO_SENDER_PREFIXES = ("mailer-daemon@", "postmaster@", "noreply@", "no-reply@")
_ABORT_COMMANDS = frozenset({"stop", "cancel", "abort", "/stop", "/cancel"})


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
        normalized = text.strip().lower().rstrip(".!")
        if normalized in _ABORT_COMMANDS:
            return ControlIntent.ABORT
        return ControlIntent.NORMAL
