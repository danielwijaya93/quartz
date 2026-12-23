"""Formatting and parsing helpers for channel inbound prompts and outbound replies."""

from __future__ import annotations

import email.utils
import re
from pathlib import Path

from markdown_it import MarkdownIt

from quartz.channels.types import InboundMessage

__all__ = [
    "NO_REPLY_SENTINEL",
    "extract_email_address",
    "format_inbound_prompt",
    "is_no_reply",
    "normalize_session_title",
    "render_markdown_html",
]

NO_REPLY_SENTINEL = "NO_REPLY"

_REPLY_PREFIX_RE = re.compile(r"^(?:(?:re|fwd|fw)\s*:\s*)+", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")

_MD = (
    MarkdownIt("commonmark", {"breaks": True, "linkify": False, "html": False})
    .enable("table")
    .enable("strikethrough")
)

_HTML_STYLE = (
    "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
    "font-size:14px;line-height:1.55;color:#1f2328;"
)

_BLOCK_CSS = (
    "pre{background:#f6f8fa;border:1px solid #d0d7de;border-radius:6px;padding:10px 12px;"
    "overflow-x:auto;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px;}"
    "code{background:#f6f8fa;border-radius:4px;padding:1px 4px;"
    "font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:0.92em;}"
    "pre code{background:transparent;padding:0;}"
    "blockquote{margin:8px 0;padding:4px 12px;border-left:3px solid #d0d7de;color:#57606a;}"
    "table{border-collapse:collapse;margin:10px 0;}"
    "th,td{border:1px solid #d0d7de;padding:6px 10px;text-align:left;}"
    "th{background:#f6f8fa;font-weight:600;}"
)


def is_no_reply(text: str | None) -> bool:
    """Return True when *text* is empty or equals the ``NO_REPLY`` sentinel."""
    if text is None:
        return True
    cleaned = text.strip().strip("`").strip()
    return not cleaned or cleaned == NO_REPLY_SENTINEL


def extract_email_address(raw: str) -> str:
    """Extract a normalized lowercase email address from a header or bare address."""
    _, addr = email.utils.parseaddr(raw)
    cleaned = addr.strip().lower()
    if cleaned:
        return cleaned
    return raw.strip().lower()


def normalize_session_title(subject: str, max_chars: int = 60) -> str:
    """Strip repeated reply/forward prefixes and whitespace to build a session title."""
    cleaned = _REPLY_PREFIX_RE.sub("", subject.strip())
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return "Email thread"
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(1, max_chars - 1)].rstrip() + "…"


def render_markdown_html(markdown_text: str) -> str:
    """Render Markdown to clean, safe HTML with minimal inline styling for email clients."""
    body_html = _MD.render(markdown_text or "")
    return f'<html><head><style>{_BLOCK_CSS}</style></head><body><div style="{_HTML_STYLE}">{body_html}</div></body></html>'


def format_inbound_prompt(
    msg: InboundMessage,
    *,
    downloaded_files: list[Path] | None = None,
    is_first_turn: bool = False,
) -> str:
    """Build the user prompt injected into a Quartz session for an inbound message."""
    sender = extract_email_address(msg.sender) or msg.sender.strip()
    header_parts = [f"channel:{msg.channel}", f"from:{sender}"]
    if is_first_turn and msg.subject.strip():
        escaped_subject = msg.subject.strip().replace('"', "'")
        header_parts.append(f'subject:"{escaped_subject}"')
    header = "[" + " ".join(header_parts) + "]"

    body = (msg.text or msg.raw_text or "").strip()
    sections = [header]
    if body:
        sections.append(body)
    if downloaded_files:
        file_lines = "\n".join(f"- {path}" for path in downloaded_files)
        sections.append(f"[attachments saved]\n{file_lines}")
    return "\n\n".join(sections)
