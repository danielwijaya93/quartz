"""Helpers for sending proactive outbound emails and binding threads to Quartz sessions."""

from __future__ import annotations

import asyncio
import mimetypes
from collections.abc import Sequence
from pathlib import Path

from quartz.channels.format import render_markdown_html
from quartz.channels.store import ChannelStore
from quartz.channels.types import ChannelAdapter, OutboundAttachment, OutboundMessage, OutboundSent

__all__ = ["paths_to_attachments", "send_proactive_email"]


def paths_to_attachments(paths: Sequence[Path]) -> tuple[OutboundAttachment, ...]:
    """Convert local file paths to :class:`OutboundAttachment` entries, validating existence."""
    attachments: list[OutboundAttachment] = []
    for raw_path in paths:
        path = Path(raw_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Attachment file not found: {raw_path}")
        guessed, _ = mimetypes.guess_type(path.name)
        attachments.append(
            OutboundAttachment(
                path=path,
                filename=path.name,
                content_type=guessed or "application/octet-stream",
            )
        )
    return tuple(attachments)


async def send_proactive_email(
    *,
    adapter: ChannelAdapter,
    store: ChannelStore | None,
    recipient: str,
    subject: str,
    text: str,
    attachments: Sequence[Path] = (),
    session_id: str | None = None,
    render_html: bool = True,
    channel: str | None = None,
) -> OutboundSent:
    """Initiate a brand-new email thread via *adapter* and optionally bind it to *session_id*.

    Persistence behavior when *store* is provided:
    - If *session_id* is non-empty, calls :meth:`ChannelStore.bind_outbound_thread`, which
      upserts the ``threads`` mapping (so a future reply resumes *session_id* in
      :class:`ChannelGateway`) and records an ``outbox`` row.
    - If *session_id* is omitted or blank, records only the ``outbox`` row for rate-limit
      accounting without creating a thread-to-session binding.
    """
    clean_recipient = recipient.strip()
    if not clean_recipient:
        raise ValueError("Recipient email address must not be empty")
    clean_subject = subject.strip() or "Quartz update"
    outbound_atts = await asyncio.to_thread(paths_to_attachments, attachments)
    html_body = render_markdown_html(text) if render_html and text.strip() else None

    sent = await adapter.send_new_thread(
        OutboundMessage(
            recipient=clean_recipient,
            subject=clean_subject,
            text=text,
            html=html_body,
            attachments=outbound_atts,
        )
    )

    if store is not None:
        effective_channel = (channel or adapter.name).strip() or adapter.name
        clean_session_id = (session_id or "").strip()
        if clean_session_id:
            await asyncio.to_thread(
                store.bind_outbound_thread,
                effective_channel,
                sent.thread_id,
                clean_session_id,
                clean_subject,
                recipient=clean_recipient,
                message_id=sent.message_id,
            )
        else:
            await asyncio.to_thread(
                store.record_outbound,
                effective_channel,
                sent.thread_id,
                None,
                sent.message_id,
            )
    return sent
