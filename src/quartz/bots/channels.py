"""Channel adapter protocol and quiet-run helpers for Quartz Bots v2."""

from __future__ import annotations

from typing import Protocol

from quartz.bots.models import ApprovalRequest


def is_quiet_noop(text: str) -> bool:
    """Return True if a scheduled/polled bot output is an explicit NO_OP."""
    return text.strip() == "NO_OP"


class ChannelAdapter(Protocol):
    """Unified channel interface implemented by Quartz UI and Telegram adapters."""

    channel_name: str

    async def send_message(
        self,
        target: str,
        text: str,
        *,
        reply_to: str | None = None,
    ) -> None: ...

    async def send_approval(
        self,
        target: str,
        request: ApprovalRequest,
    ) -> None: ...
