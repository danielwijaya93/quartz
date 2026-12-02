"""Quartz chat `@mention` routing and `QuartzChannelAdapter` for Bots v2."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from quartz.bots.approvals import ApprovalBroker
from quartz.bots.models import ApprovalDecision, ApprovalRequest, BotSpec
from quartz.bots.scoping import KernelScope
from quartz.bots.store import BotStore

_LEADING_MENTION_RE = re.compile(
    r"^@([a-zA-Z0-9][a-zA-Z0-9._-]{0,63})(?:\s+(.*))?$",
    re.DOTALL,
)


class MentionRouteError(ValueError):
    """Raised when a leading `@bot_id` refers to a bot that cannot accept Quartz mentions."""


@dataclass(frozen=True, slots=True)
class ParsedMention:
    """Result of parsing a leading `@<bot_id>` mention from a Quartz chat prompt."""

    bot_id: str
    prompt: str
    raw_mention: str


@dataclass(frozen=True, slots=True)
class MentionResolution:
    """Validated bot routing target, thread mapping, and immutable kernel scope."""

    bot: BotSpec
    scope: KernelScope
    prompt: str
    thread_key: str
    bot_session_id: str


def parse_leading_mention(text: str) -> ParsedMention | None:
    """Parse a leading `@<bot_id>` mention followed by whitespace or end of string.

    Paths such as `@src/main.py` do not match because `/` is neither a valid
    bot-id character nor whitespace.
    """
    stripped = text.lstrip()
    if not stripped.startswith("@"):
        return None
    match = _LEADING_MENTION_RE.match(stripped)
    if match is None:
        return None
    bot_id = match.group(1)
    body = (match.group(2) or "").strip()
    return ParsedMention(bot_id=bot_id, prompt=body, raw_mention=f"@{bot_id}")


def resolve_bot_mention(
    text: str,
    *,
    bot_store: BotStore,
    session_id: str,
    target_session_id: str | None = None,
) -> MentionResolution | None:
    """Resolve a leading `@<bot_id>` mention against `BotStore`.

    Returns `None` when the message has no leading mention or the identifier is
    not a known bot (allowing regular `@file` mentions to pass through).
    Raises `MentionRouteError` when the bot exists but is disabled or disallows
    Quartz mentions.
    """
    parsed = parse_leading_mention(text)
    if parsed is None:
        return None
    bot = bot_store.get_bot(parsed.bot_id)
    if bot is None:
        return None
    if not bot.enabled:
        raise MentionRouteError(f"Bot @{bot.id} is disabled.")
    if not (bot.wakeups.quartz.enabled and bot.wakeups.quartz.allow_mentions):
        raise MentionRouteError(f"Bot @{bot.id} does not allow Quartz @mentions.")

    existing = bot_store.get_thread_session(bot.id, "quartz", session_id)
    mapped_session_id = target_session_id or existing or session_id
    bot_store.set_thread_session(bot.id, "quartz", session_id, mapped_session_id)

    return MentionResolution(
        bot=bot,
        scope=KernelScope.from_bot_spec(bot),
        prompt=parsed.prompt,
        thread_key=session_id,
        bot_session_id=mapped_session_id,
    )


class QuartzChannelAdapter:
    """`ChannelAdapter` emitting bot replies and inline approval cards over Quartz WS."""

    channel_name: str = "quartz"

    def __init__(
        self,
        emit: Callable[[str, dict[str, Any]], None],
        *,
        approval_broker: ApprovalBroker | None = None,
        bot_id: str | None = None,
        bot_name: str | None = None,
    ) -> None:
        self._emit = emit
        self._approval_broker = approval_broker
        self._bot_id = bot_id
        self._bot_name = bot_name

    async def send_message(
        self,
        target: str,
        text: str,
        *,
        reply_to: str | None = None,
        bot_id: str | None = None,
        bot_name: str | None = None,
    ) -> None:
        resolved_id = bot_id if bot_id is not None else (self._bot_id or "")
        resolved_name = bot_name if bot_name is not None else (self._bot_name or resolved_id or "Bot")
        self._emit(
            target,
            {
                "type": "bot_reply",
                "botId": resolved_id,
                "botName": resolved_name,
                "text": text,
                "replyTo": reply_to,
                "sessionId": target,
            },
        )

    async def send_approval(
        self,
        target: str,
        request: ApprovalRequest,
    ) -> None:
        self._emit(
            target,
            {
                "type": "bot_approval_request",
                "requestId": request.request_id,
                "botId": request.bot_id,
                "channel": request.channel,
                "threadKey": request.thread_key,
                "action": request.action,
                "status": request.status,
                "expiresAt": request.expires_at,
                "createdAt": request.created_at,
            },
        )

    def resolve_approval(
        self,
        request_id: str,
        decision: ApprovalDecision,
        *,
        actor: str = "quartz_ui",
        target: str | None = None,
    ) -> bool:
        """Resolve an approval via `ApprovalBroker` and emit a resolution frame if won."""
        if self._approval_broker is None:
            raise RuntimeError("ApprovalBroker is not configured on QuartzChannelAdapter")
        req = self._approval_broker.get_request(request_id)
        won = self._approval_broker.resolve(request_id, decision, actor)
        if won:
            emit_target = target if target is not None else (req.thread_key if req is not None else "")
            self._emit(
                emit_target,
                {
                    "type": "bot_approval_resolved",
                    "requestId": request_id,
                    "decision": decision,
                    "actor": actor,
                },
            )
        return won
