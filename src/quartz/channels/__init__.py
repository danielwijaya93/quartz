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
    sanitize_filename,
    strip_html,
    strip_quoted_reply,
)
from quartz.channels.gateway import ChannelGateway, ChannelTurnView, GatewayConfig, ThreadActor
from quartz.channels.guard import ControlIntent, GuardAction, GuardDecision, InboundGuard
from quartz.channels.jmap import (
    JmapAdapter,
    JmapConfig,
    JmapSession,
    load_password,
    parse_jmap_email,
)
from quartz.channels.outbound import send_proactive_email
from quartz.channels.store import ChannelStore, ThreadRecord
from quartz.channels.types import (
    ChannelAdapter,
    InboundAttachment,
    InboundMessage,
    MessageHandler,
    OutboundAttachment,
    OutboundMessage,
    OutboundReply,
    OutboundSent,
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
    "JmapAdapter",
    "JmapConfig",
    "JmapSession",
    "MessageHandler",
    "OutboundAttachment",
    "OutboundMessage",
    "OutboundReply",
    "OutboundSent",
    "ThreadActor",
    "ThreadRecord",
    "extract_email_address",
    "format_inbound_prompt",
    "is_no_reply",
    "load_api_key",
    "load_password",
    "normalize_session_title",
    "parse_agentmail_message",
    "parse_jmap_email",
    "render_markdown_html",
    "sanitize_filename",
    "send_proactive_email",
    "strip_html",
    "strip_quoted_reply",
]
