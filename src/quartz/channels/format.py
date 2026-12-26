"""Formatting and parsing helpers for channel inbound prompts and outbound replies."""

from __future__ import annotations

import email.utils
import html as _html_mod
import re
from collections.abc import Sequence
from html.parser import HTMLParser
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
    "sanitize_filename",
    "strip_html",
    "strip_quoted_reply",
]

NO_REPLY_SENTINEL = "NO_REPLY"

_REPLY_PREFIX_RE = re.compile(r"^(?:(?:re|fwd|fw)\s*:\s*)+", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")
_HTML_SKIP_TAGS = frozenset({"script", "style"})
_HTML_BLOCK_TAGS = frozenset(
    {"br", "p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "td", "th", "blockquote", "pre", "hr"}
)
_ORIG_MSG_RE = re.compile(r"^\s*-{2,}\s*Original Message\s*-{2,}\s*$", re.IGNORECASE)
_OUTLOOK_RULE_RE = re.compile(r"^\s*_{10,}\s*$")
_OUTLOOK_HEADER_RE = re.compile(r"^\s*(?:From|Sent|To|Cc|Date|Subject):\s+\S", re.IGNORECASE)
_OUTLOOK_FROM_RE = re.compile(r"^\s*From:\s+\S", re.IGNORECASE)
_SIGNATURE_DELIM_RE = re.compile(r"^\s*(?:--|—)\s*$")
_MOBILE_FOOTER_RE = re.compile(r"^\s*(?:sent from my |get outlook for |sent (?:using|with) )", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_MAX_FILENAME_BYTES = 255
_ATTRIBUTION_RE = re.compile(r"^\s*On\b.+\bwrote:\s*$", re.IGNORECASE)
_ATTRIBUTION_START_RE = re.compile(r"^\s*On\b", re.IGNORECASE)
_WROTE_END_RE = re.compile(r"\bwrote:\s*$", re.IGNORECASE)
_MAX_ATTRIBUTION_LINES = 3
_MAX_ATTRIBUTION_CHARS = 300
_MAX_TRAILING_SIG_LINES = 8


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _HTML_SKIP_TAGS:
            self._skip_depth += 1
        elif lower in _HTML_BLOCK_TAGS and self._skip_depth == 0:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _HTML_SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif lower in _HTML_BLOCK_TAGS and self._skip_depth == 0:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _HTML_SKIP_TAGS:
            return
        if lower in _HTML_BLOCK_TAGS and self._skip_depth == 0:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [line.strip() for line in raw.splitlines()]
        collapsed: list[str] = []
        for line in lines:
            if not line and (not collapsed or not collapsed[-1]):
                continue
            collapsed.append(line)
        return "\n".join(collapsed).strip()


def strip_html(raw_html: str) -> str:
    """Extract readable plain text from HTML, dropping script/style blocks."""
    parser = _HTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.get_text()


def _is_outlook_separator(lines: list[str], idx: int) -> bool:
    """Return True when an underscore rule is followed by Outlook reply headers."""
    checked: list[str] = []
    for candidate in lines[idx + 1 :]:
        if not candidate.strip():
            continue
        checked.append(candidate)
        if len(checked) >= 3:
            break
    if not checked:
        return False
    if _OUTLOOK_FROM_RE.match(checked[0]):
        return True
    header_hits = sum(1 for item in checked if _OUTLOOK_HEADER_RE.match(item))
    return header_hits >= 2


def _find_reply_separator_index(lines: list[str]) -> int:
    """Locate the first reply separator outside fenced code blocks."""
    in_fence = False
    for idx, line in enumerate(lines):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if _ORIG_MSG_RE.match(line):
            return idx
        if _OUTLOOK_RULE_RE.match(line) and _is_outlook_separator(lines, idx):
            return idx
    return len(lines)


def _strip_trailing_signature(lines: list[str]) -> list[str]:
    """Tentatively strip a trailing signature block or mobile footer below a quote."""
    end = len(lines)
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    if end == 0:
        return []
    start = max(0, end - _MAX_TRAILING_SIG_LINES)
    for idx in range(end - 1, start - 1, -1):
        if _SIGNATURE_DELIM_RE.match(lines[idx]):
            return lines[:idx]
    mobile_start = max(0, end - 3)
    for idx in range(end - 1, mobile_start - 1, -1):
        if _MOBILE_FOOTER_RE.match(lines[idx]):
            return lines[:idx]
    return lines[:end]


def _find_attribution_start(lines: list[str]) -> int | None:
    """Return the start index of a 1-, 2-, or 3-line ``On ... wrote:`` header."""
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return None
    for span in range(1, _MAX_ATTRIBUTION_LINES + 1):
        if len(lines) < span:
            continue
        tail = lines[-span:]
        if any(not item.strip() or item.lstrip().startswith(">") for item in tail):
            continue
        if not _ATTRIBUTION_START_RE.match(tail[0]) or not _WROTE_END_RE.search(tail[-1]):
            continue
        joined = " ".join(item.strip() for item in tail)
        if len(joined) <= _MAX_ATTRIBUTION_CHARS and _ATTRIBUTION_RE.match(joined):
            return len(lines) - span
    return None


def _pop_trailing_quote_lines(lines: list[str]) -> bool:
    """Pop trailing ``>`` quote lines (and blank lines between them)."""
    while lines and not lines[-1].strip():
        lines.pop()
    saw_quote = False
    while lines:
        stripped = lines[-1].strip()
        if not stripped:
            lines.pop()
            continue
        if stripped.startswith(">"):
            saw_quote = True
            lines.pop()
            continue
        break
    return saw_quote


def strip_quoted_reply(text: str) -> str:
    """Strip common trailing email quote blocks and reply separators."""
    if not text or not text.strip():
        return ""
    raw_lines = text.splitlines()
    cut_index = _find_reply_separator_index(raw_lines)
    lines = raw_lines[:cut_index]

    work = _strip_trailing_signature(lines)
    while work and not work[-1].strip():
        work.pop()
    if not (work and work[-1].strip().startswith(">")):
        work = list(lines)

    saw_trailing_quote = _pop_trailing_quote_lines(work)
    if saw_trailing_quote:
        attr_start = _find_attribution_start(work)
        if attr_start is not None:
            lines = work[:attr_start]

    cleaned = "\n".join(lines).strip()
    return cleaned if cleaned else text.strip()


def _truncate_utf8_filename(name: str, max_bytes: int = _MAX_FILENAME_BYTES) -> str:
    if len(name.encode("utf-8")) <= max_bytes:
        return name
    suffix = Path(name).suffix
    suffix_bytes = suffix.encode("utf-8")
    if suffix and len(suffix_bytes) < max_bytes:
        stem = name[: len(name) - len(suffix)]
        budget = max_bytes - len(suffix_bytes)
    else:
        stem = name
        suffix = ""
        budget = max_bytes
    truncated_stem = stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip()
    if not truncated_stem or truncated_stem in {".", ".."}:
        fallback = "attachment" + suffix
        return fallback if suffix and len(fallback.encode("utf-8")) <= max_bytes else "attachment"
    return truncated_stem + suffix


def sanitize_filename(filename: str) -> str:
    """Strip control characters, directory components, dot-segments, and cap UTF-8 length."""
    cleaned = _CONTROL_CHARS_RE.sub("", filename)
    candidate = cleaned.replace("\\", "/").split("/")[-1].strip()
    if not candidate or candidate in {".", ".."}:
        return "attachment"
    candidate = _truncate_utf8_filename(candidate)
    if not candidate or candidate in {".", ".."}:
        return "attachment"
    return candidate


_MD = (
    MarkdownIt("commonmark", {"breaks": True, "linkify": False, "html": False}).enable("table").enable("strikethrough")
)

_HTML_STYLE = (
    "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
    "font-size:14px;line-height:1.55;color:#1f2328;"
)

_PRE_INLINE_STYLE = (
    "background:#f6f8fa;border:1px solid #d0d7de;border-radius:6px;padding:10px 12px;"
    "overflow-x:auto;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px;"
)
_CODE_INLINE_STYLE = (
    "background:#f6f8fa;border-radius:4px;padding:1px 4px;"
    "font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:0.92em;"
)
_PRE_CODE_INLINE_STYLE = (
    "background:transparent;padding:0;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;"
)
_BLOCKQUOTE_INLINE_STYLE = "margin:8px 0;padding:4px 12px;border-left:3px solid #d0d7de;color:#57606a;"
_TABLE_INLINE_STYLE = "border-collapse:collapse;margin:10px 0;"
_TH_INLINE_STYLE = "border:1px solid #d0d7de;padding:6px 10px;text-align:left;background:#f6f8fa;font-weight:600;"
_TD_INLINE_STYLE = "border:1px solid #d0d7de;padding:6px 10px;text-align:left;"
_FOOTER_INLINE_STYLE = (
    "margin-top:16px;padding-top:8px;border-top:1px solid #d0d7de;"
    "font-size:12px;color:#57606a;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;"
)

_BLOCK_CSS = (
    ":root{color-scheme:light dark;}"
    f"pre{{{_PRE_INLINE_STYLE}}}"
    f"code{{{_CODE_INLINE_STYLE}}}"
    "pre code{background:transparent;padding:0;}"
    f"blockquote{{{_BLOCKQUOTE_INLINE_STYLE}}}"
    f"table{{{_TABLE_INLINE_STYLE}}}"
    "th,td{border:1px solid #d0d7de;padding:6px 10px;text-align:left;}"
    "th{background:#f6f8fa;font-weight:600;}"
    ".diff-add{color:#1a7f37;background:rgba(46,160,67,0.12);}"
    ".diff-del{color:#cf222e;background:rgba(248,81,73,0.12);}"
    ".diff-hunk{color:#0969da;}"
    "@media (prefers-color-scheme: dark){"
    "body,.quartz-body{background:#0d1117;color:#e6edf3 !important;}"
    "pre,code,th{background:#161b22 !important;border-color:#30363d !important;color:#e6edf3 !important;}"
    "pre code{background:transparent !important;}"
    "td{border-color:#30363d !important;}"
    "blockquote,.quartz-footer{border-color:#30363d !important;color:#8b949e !important;}"
    ".diff-add{color:#3fb950 !important;background:rgba(46,160,67,0.18) !important;}"
    ".diff-del{color:#f85149 !important;background:rgba(248,81,73,0.18) !important;}"
    ".diff-hunk{color:#58a6ff !important;}"
    "}"
)

_DIFF_CODE_RE = re.compile(
    r'(<pre\b[^>]*><code\b[^>]*class="[^"]*\blanguage-diff\b[^"]*"[^>]*>)(.*?)(</code></pre>)',
    re.DOTALL,
)
_PRE_CODE_OPEN_RE = re.compile(r"(<pre\b[^>]*><code)(\b[^>]*)?>")
_TABLE_BLOCK_RE = re.compile(r"(<table\b[^>]*>.*?</table>)", re.DOTALL)


def _colorize_diff_code(match: re.Match[str]) -> str:
    prefix, content, suffix = match.group(1), match.group(2), match.group(3)
    colored: list[str] = []
    for line in content.splitlines(keepends=True):
        if line.startswith("+") and not line.startswith("+++"):
            colored.append(
                f'<span class="diff-add" style="color:#1a7f37;background:rgba(46,160,67,0.12);">{line}</span>'
            )
        elif line.startswith("-") and not line.startswith("---"):
            colored.append(
                f'<span class="diff-del" style="color:#cf222e;background:rgba(248,81,73,0.12);">{line}</span>'
            )
        elif line.startswith("@@"):
            colored.append(f'<span class="diff-hunk" style="color:#0969da;">{line}</span>')
        else:
            colored.append(line)
    return prefix + "".join(colored) + suffix


def _add_inline_email_styles(body_html: str) -> str:
    styled = body_html
    styled = styled.replace("<pre>", f'<pre style="{_PRE_INLINE_STYLE}">')
    styled = styled.replace("<code>", f'<code style="{_CODE_INLINE_STYLE}">')
    # Reset code tags immediately inside <pre> so they don't inherit inline badge padding/background.
    styled = re.sub(
        r'(<pre\b[^>]*>)<code style="[^"]*">',
        rf'\1<code style="{_PRE_CODE_INLINE_STYLE}">',
        styled,
    )
    styled = _PRE_CODE_OPEN_RE.sub(
        lambda m: (
            m.group(0)
            if "style=" in (m.group(2) or "")
            else f'{m.group(1)}{m.group(2) or ""} style="{_PRE_CODE_INLINE_STYLE}">'
        ),
        styled,
    )
    styled = styled.replace("<blockquote>", f'<blockquote style="{_BLOCKQUOTE_INLINE_STYLE}">')
    styled = styled.replace("<table>", f'<table style="{_TABLE_INLINE_STYLE}">')
    styled = styled.replace("<th>", f'<th style="{_TH_INLINE_STYLE}">')
    styled = styled.replace("<td>", f'<td style="{_TD_INLINE_STYLE}">')
    styled = re.sub(r"<th\s+", f'<th style="{_TH_INLINE_STYLE}" ', styled)
    styled = re.sub(r"<td\s+", f'<td style="{_TD_INLINE_STYLE}" ', styled)
    styled = _DIFF_CODE_RE.sub(_colorize_diff_code, styled)
    styled = _TABLE_BLOCK_RE.sub(r'<div style="overflow-x:auto">\1</div>', styled)
    return styled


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


def render_markdown_html(markdown_text: str, *, footer: str | None = None) -> str:
    """Render Markdown to clean, safe HTML with inline + dark-mode styling for email clients."""
    body_html = _add_inline_email_styles(_MD.render(markdown_text or ""))
    footer_html = ""
    if footer and footer.strip():
        footer_html = (
            f'<div class="quartz-footer" style="{_FOOTER_INLINE_STYLE}">{_html_mod.escape(footer.strip())}</div>'
        )
    return (
        f'<html><head><meta name="color-scheme" content="light dark">'
        f"<style>{_BLOCK_CSS}</style></head>"
        f'<body><div class="quartz-body" style="{_HTML_STYLE}">{body_html}{footer_html}</div></body></html>'
    )


def format_inbound_prompt(
    msg: InboundMessage,
    *,
    downloaded_files: list[Path] | None = None,
    skipped_attachments: Sequence[str] | None = None,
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
    if skipped_attachments:
        skipped_text = "; ".join(str(item) for item in skipped_attachments if str(item).strip())
        if skipped_text:
            sections.append(f"[Note: Attachment(s) skipped: {skipped_text}]")
    return "\n\n".join(sections)
