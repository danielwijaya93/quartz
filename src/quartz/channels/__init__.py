"""External communication channels (email, etc.) hosted in-process on Quartz."""

from __future__ import annotations

from quartz.channels.agentmail import AgentMailAdapter, load_api_key, parse_agentmail_message
from quartz.channels.doctor import (
    DoctorCheck,
    DoctorOptions,
    DoctorProbes,
    DoctorReport,
    parse_systemd_unit_execstart,
    run_channel_doctor,
)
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
from quartz.channels.setup import SetupMode, SetupResult, run_channel_setup
from quartz.channels.stalwart_provision import (
    StalwartAccountSpec,
    StalwartProvisionError,
    StalwartProvisionSpec,
    bootstrap_stalwart,
    configure_stalwart,
)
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
    "DoctorCheck",
    "DoctorOptions",
    "DoctorProbes",
    "DoctorReport",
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
    "SetupMode",
    "SetupResult",
    "StalwartAccountSpec",
    "StalwartProvisionError",
    "StalwartProvisionSpec",
    "ThreadActor",
    "ThreadRecord",
    "bootstrap_stalwart",
    "configure_stalwart",
    "extract_email_address",
    "format_inbound_prompt",
    "is_no_reply",
    "load_api_key",
    "load_password",
    "normalize_session_title",
    "parse_agentmail_message",
    "parse_jmap_email",
    "parse_systemd_unit_execstart",
    "render_markdown_html",
    "run_channel_doctor",
    "run_channel_setup",
    "sanitize_filename",
    "send_proactive_email",
    "strip_html",
    "strip_quoted_reply",
]
