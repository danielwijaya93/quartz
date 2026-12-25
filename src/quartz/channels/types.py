"""Shared value types and adapter protocol for Quartz communication channels."""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol, runtime_checkable

__all__ = [
    "ChannelAdapter",
    "InboundAttachment",
    "InboundMessage",
    "MessageHandler",
    "OutboundAttachment",
    "OutboundMessage",
    "OutboundReply",
    "OutboundSent",
]

type MessageHandler = Callable[["InboundMessage"], Awaitable[None]]


@dataclasses.dataclass(frozen=True, slots=True)
class InboundAttachment:
    """Metadata for a file attached to an inbound channel message."""

    attachment_id: str
    filename: str
    content_type: str = "application/octet-stream"
    size: int | None = None
    download_url: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class InboundMessage:
    """Normalized inbound message delivered by any channel adapter."""

    channel: str
    thread_id: str
    message_id: str
    sender: str
    sender_name: str | None
    subject: str
    text: str
    raw_text: str
    timestamp: str
    labels: tuple[str, ...] = ()
    headers: dict[str, str] = dataclasses.field(default_factory=dict)
    attachments: tuple[InboundAttachment, ...] = ()
    is_authenticated: bool = False  # fail closed: adapters must positively verify
    is_spam: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class OutboundAttachment:
    """Local file to send alongside an outbound reply."""

    path: Path
    filename: str
    content_type: str = "application/octet-stream"


@dataclasses.dataclass(frozen=True, slots=True)
class OutboundReply:
    """Normalized outbound reply handed from the gateway to a channel adapter."""

    thread_id: str
    in_reply_to: str | None
    text: str
    html: str | None = None
    attachments: tuple[OutboundAttachment, ...] = ()
    subject: str | None = None
    recipient: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class OutboundMessage:
    """Normalized proactive outbound message that starts a new channel thread."""

    recipient: str
    subject: str
    text: str
    html: str | None = None
    attachments: tuple[OutboundAttachment, ...] = ()


@dataclasses.dataclass(frozen=True, slots=True)
class OutboundSent:
    """Identifiers returned after a channel adapter sends a new outbound thread."""

    thread_id: str
    message_id: str | None = None


@runtime_checkable
class ChannelAdapter(Protocol):
    """Transport adapter connecting an external channel (email, chat, etc.) to Quartz."""

    @property
    def name(self) -> str: ...

    @property
    def self_address(self) -> str: ...

    async def start(self, on_message: MessageHandler) -> None:
        """Run the live push/stream loop until cancelled or closed."""
        ...

    async def catch_up(self, on_message: MessageHandler) -> int:
        """Fetch recent/unread messages missed while offline; return count dispatched."""
        ...

    async def send_reply(self, reply: OutboundReply) -> str | None:
        """Send an outbound reply; return the provider's sent message ID if available."""
        ...

    async def send_new_thread(self, message: OutboundMessage) -> OutboundSent:
        """Send a proactive outbound message starting a new thread; return thread/message IDs."""
        ...

    async def mark_processed(self, message: InboundMessage) -> None:
        """Best-effort mark an inbound message as read/processed on the remote service."""
        ...

    async def download_attachment(
        self,
        message: InboundMessage,
        attachment: InboundAttachment,
        dest_dir: Path,
    ) -> Path | None:
        """Download an attachment into *dest_dir*; return the saved file path or None."""
        ...

    async def close(self) -> None:
        """Release network/transport resources cleanly."""
        ...
