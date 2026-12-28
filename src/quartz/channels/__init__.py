"""External communication channels (email, etc.) hosted in-process on Quartz."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from quartz.channels.config import (
        DEFAULT_CHANNEL_CONFIG_PATH,
        get_channel_entry,
        list_channel_entries,
        load_channel_registry,
        save_channel_entry,
    )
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
    from quartz.channels.mailbox_proxy import MailboxProxyServer, ProxyMailboxAdapter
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

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "DEFAULT_CHANNEL_CONFIG_PATH": ("quartz.channels.config", "DEFAULT_CHANNEL_CONFIG_PATH"),
    "get_channel_entry": ("quartz.channels.config", "get_channel_entry"),
    "list_channel_entries": ("quartz.channels.config", "list_channel_entries"),
    "load_channel_registry": ("quartz.channels.config", "load_channel_registry"),
    "save_channel_entry": ("quartz.channels.config", "save_channel_entry"),
    "DoctorCheck": ("quartz.channels.doctor", "DoctorCheck"),
    "DoctorOptions": ("quartz.channels.doctor", "DoctorOptions"),
    "DoctorProbes": ("quartz.channels.doctor", "DoctorProbes"),
    "DoctorReport": ("quartz.channels.doctor", "DoctorReport"),
    "parse_systemd_unit_execstart": ("quartz.channels.doctor", "parse_systemd_unit_execstart"),
    "run_channel_doctor": ("quartz.channels.doctor", "run_channel_doctor"),
    "NO_REPLY_SENTINEL": ("quartz.channels.format", "NO_REPLY_SENTINEL"),
    "extract_email_address": ("quartz.channels.format", "extract_email_address"),
    "format_inbound_prompt": ("quartz.channels.format", "format_inbound_prompt"),
    "is_no_reply": ("quartz.channels.format", "is_no_reply"),
    "normalize_session_title": ("quartz.channels.format", "normalize_session_title"),
    "render_markdown_html": ("quartz.channels.format", "render_markdown_html"),
    "sanitize_filename": ("quartz.channels.format", "sanitize_filename"),
    "strip_html": ("quartz.channels.format", "strip_html"),
    "strip_quoted_reply": ("quartz.channels.format", "strip_quoted_reply"),
    "ChannelGateway": ("quartz.channels.gateway", "ChannelGateway"),
    "ChannelTurnView": ("quartz.channels.gateway", "ChannelTurnView"),
    "GatewayConfig": ("quartz.channels.gateway", "GatewayConfig"),
    "ThreadActor": ("quartz.channels.gateway", "ThreadActor"),
    "ControlIntent": ("quartz.channels.guard", "ControlIntent"),
    "GuardAction": ("quartz.channels.guard", "GuardAction"),
    "GuardDecision": ("quartz.channels.guard", "GuardDecision"),
    "InboundGuard": ("quartz.channels.guard", "InboundGuard"),
    "JmapAdapter": ("quartz.channels.jmap", "JmapAdapter"),
    "JmapConfig": ("quartz.channels.jmap", "JmapConfig"),
    "JmapSession": ("quartz.channels.jmap", "JmapSession"),
    "load_password": ("quartz.channels.jmap", "load_password"),
    "parse_jmap_email": ("quartz.channels.jmap", "parse_jmap_email"),
    "MailboxProxyServer": ("quartz.channels.mailbox_proxy", "MailboxProxyServer"),
    "ProxyMailboxAdapter": ("quartz.channels.mailbox_proxy", "ProxyMailboxAdapter"),
    "send_proactive_email": ("quartz.channels.outbound", "send_proactive_email"),
    "SetupMode": ("quartz.channels.setup", "SetupMode"),
    "SetupResult": ("quartz.channels.setup", "SetupResult"),
    "run_channel_setup": ("quartz.channels.setup", "run_channel_setup"),
    "StalwartAccountSpec": ("quartz.channels.stalwart_provision", "StalwartAccountSpec"),
    "StalwartProvisionError": ("quartz.channels.stalwart_provision", "StalwartProvisionError"),
    "StalwartProvisionSpec": ("quartz.channels.stalwart_provision", "StalwartProvisionSpec"),
    "bootstrap_stalwart": ("quartz.channels.stalwart_provision", "bootstrap_stalwart"),
    "configure_stalwart": ("quartz.channels.stalwart_provision", "configure_stalwart"),
    "ChannelStore": ("quartz.channels.store", "ChannelStore"),
    "ThreadRecord": ("quartz.channels.store", "ThreadRecord"),
    "ChannelAdapter": ("quartz.channels.types", "ChannelAdapter"),
    "InboundAttachment": ("quartz.channels.types", "InboundAttachment"),
    "InboundMessage": ("quartz.channels.types", "InboundMessage"),
    "MessageHandler": ("quartz.channels.types", "MessageHandler"),
    "OutboundAttachment": ("quartz.channels.types", "OutboundAttachment"),
    "OutboundMessage": ("quartz.channels.types", "OutboundMessage"),
    "OutboundReply": ("quartz.channels.types", "OutboundReply"),
    "OutboundSent": ("quartz.channels.types", "OutboundSent"),
}

__all__ = [
    "DEFAULT_CHANNEL_CONFIG_PATH",
    "NO_REPLY_SENTINEL",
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
    "MailboxProxyServer",
    "MessageHandler",
    "OutboundAttachment",
    "OutboundMessage",
    "OutboundReply",
    "OutboundSent",
    "ProxyMailboxAdapter",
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
    "get_channel_entry",
    "is_no_reply",
    "list_channel_entries",
    "load_channel_registry",
    "load_password",
    "normalize_session_title",
    "parse_jmap_email",
    "parse_systemd_unit_execstart",
    "render_markdown_html",
    "run_channel_doctor",
    "run_channel_setup",
    "sanitize_filename",
    "save_channel_entry",
    "send_proactive_email",
    "strip_html",
    "strip_quoted_reply",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    value = getattr(importlib.import_module(mod_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
