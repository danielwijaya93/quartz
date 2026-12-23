"""External communication channels (email, etc.) hosted in-process on Quartz."""

from __future__ import annotations

from quartz.channels.agentmail import AgentMailAdapter, load_api_key, parse_agentmail_message
from quartz.channels.format import (
    NO_REPLY_SENTINEL,
    extract_email_address,
    format_inbound_prompt,
    is_no_reply,
    normalize_session_title,
    render_markdown_html,
)
from quartz.channels.gateway import ChannelGateway, ChannelTurnView, GatewayConfig, ThreadActor
from quartz.channels.guard import ControlIntent, GuardAction, GuardDecision, InboundGuard
from quartz.channels.store import ChannelStore, ThreadRecord
from quartz.channels.types import (
    ChannelAdapter,
    InboundAttachment,
    InboundMessage,
    MessageHandler,
    OutboundAttachment,
    OutboundReply,
)

__all__ = [
    "NO_REPLY_SENTINEL",
    "AgentMailAdapter",
    "ChannelAdapter",
    "ChannelGateway",
    "ChannelStore",
    "ChannelTurnView",
    "ControlIntent",
    "GatewayConfig",
    "GuardAction",
    "GuardDecision",
    "InboundAttachment",
    "InboundGuard",
    "InboundMessage",
    "MessageHandler",
    "OutboundAttachment",
    "OutboundReply",
    "ThreadActor",
    "ThreadRecord",
    "extract_email_address",
    "format_inbound_prompt",
    "is_no_reply",
    "load_api_key",
    "normalize_session_title",
    "parse_agentmail_message",
    "render_markdown_html",
]
