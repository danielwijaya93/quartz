"""Multimodal attachment loading, inline `@path` extraction, and pruning helpers."""

from __future__ import annotations

import re
import shlex
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from quartz.media import (
    IMAGE_MIME_TYPES,
    MEDIA_MIME_TYPES,
    ImageAttachment,
    MediaAttachment,
    load_image_file,
    load_media_file,
    media_part_modality,
    modality_for_mime,
)
from quartz.media import (
    MAX_IMAGE_BYTES as MAX_IMAGE_BYTES,
)
from quartz.media import (
    parse_data_url as parse_data_url,
)

_MENTION_RE = re.compile(r"""@(?:"([^"]+)"|'([^']+)'|(\S+))""")
_LEADING_DELIMS = "(["
_TRAILING_PUNCT = ".,;:!?)]"


def _mention_paths(text: str) -> list[str]:
    """Extract raw ``@path`` mention strings, honoring quotes and surrounding punctuation."""
    paths: list[str] = []
    for m in _MENTION_RE.finditer(text):
        start = m.start()
        if start > 0 and not (text[start - 1].isspace() or text[start - 1] in _LEADING_DELIMS):
            continue
        quoted = m.group(1) or m.group(2)
        raw = quoted if quoted else (m.group(3) or "").rstrip(_TRAILING_PUNCT)
        if raw:
            paths.append(raw)
    return paths


def extract_inline_media_mentions(
    text: str,
    cwd: Path,
    *,
    allowed_modalities: Collection[str] | None = None,
) -> list[MediaAttachment]:
    """Find ``@path`` tokens in ``text`` that point to existing supported media files.

    When ``allowed_modalities`` is ``None`` (model capabilities unknown), defaults to
    ``{"image"}`` so text-only or unknown models do not receive audio/video/PDF blobs
    they might reject. When the active model advertises ``audio``/``video``/``file``,
    matching ``@path`` mentions are attached automatically.
    """
    allowed = frozenset(allowed_modalities) if allowed_modalities is not None else frozenset({"image"})
    attachments: list[MediaAttachment] = []
    seen: set[Path] = set()
    for raw_path in _mention_paths(text):
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = cwd / candidate
        resolved = candidate.resolve()
        if resolved in seen or not resolved.is_file():
            continue
        mime = MEDIA_MIME_TYPES.get(resolved.suffix.lower())
        if not mime:
            continue
        if modality_for_mime(mime) not in allowed:
            continue
        seen.add(resolved)
        attachments.append(load_media_file(resolved))
    return attachments


def extract_inline_image_mentions(text: str, cwd: Path) -> list[ImageAttachment]:
    """Find ``@path`` tokens in ``text`` that point to existing supported image files."""
    attachments: list[ImageAttachment] = []
    seen: set[Path] = set()
    for raw_path in _mention_paths(text):
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = cwd / candidate
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        if resolved.suffix.lower() in IMAGE_MIME_TYPES and resolved.is_file():
            seen.add(resolved)
            attachments.append(load_image_file(resolved))
    return attachments


def build_user_content(
    text: str, attachments: Sequence[MediaAttachment]
) -> str | list[dict[str, Any]]:
    """Build OpenAI-compatible user message content (plain str when no attachments)."""
    if not attachments:
        return text
    parts: list[dict[str, Any]] = []
    if text:
        parts.append({"type": "text", "text": text})
    parts.extend(att.to_openai_part() for att in attachments)
    return parts


def content_to_text(content: Any, *, image_placeholder: str = "[image]") -> str:
    """Convert string or multimodal content list into a readable text summary."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text = str(block.get("text", ""))
                if text:
                    parts.append(text)
                continue
            mod = media_part_modality(block)
            if mod == "image":
                parts.append(image_placeholder)
            elif mod == "audio":
                parts.append("[audio]")
            elif mod == "video":
                parts.append("[video]")
            elif mod == "file":
                file_obj = block.get("file")
                fname = file_obj.get("filename") if isinstance(file_obj, dict) else None
                parts.append(f"[file: {fname}]" if fname else "[file]")
        return "\n".join(parts)
    return str(content or "")


def prune_old_media(
    messages: list[dict[str, Any]], *, keep_recent: int = 2
) -> list[dict[str, Any]]:
    """Return a copy of ``messages`` keeping only the most recent ``keep_recent`` media parts.

    Older image/audio/video/file parts are replaced with a lightweight text placeholder
    so multi-turn multimodal sessions do not re-send stale base64 payloads on every turn,
    while the persisted ``messages`` list remains untouched for session replay/UI.
    """
    media_positions: list[tuple[int, int, str]] = []
    for msg_idx, msg in enumerate(messages):
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part_idx, part in enumerate(content):
            if isinstance(part, dict):
                mod = media_part_modality(part)
                if mod is not None:
                    media_positions.append((msg_idx, part_idx, mod))

    if len(media_positions) <= keep_recent:
        return messages

    to_omit: dict[tuple[int, int], str] = {
        (m, p): mod for m, p, mod in media_positions[: len(media_positions) - max(0, keep_recent)]
    }
    omit_msgs = {m for m, _ in to_omit}
    pruned: list[dict[str, Any]] = []
    for msg_idx, msg in enumerate(messages):
        content = msg.get("content")
        if not isinstance(content, list) or msg_idx not in omit_msgs:
            pruned.append(msg)
            continue
        new_parts = [
            {"type": "text", "text": f"[omitted older {to_omit[(msg_idx, part_idx)]}]"}
            if (msg_idx, part_idx) in to_omit
            else part
            for part_idx, part in enumerate(content)
        ]
        pruned.append({**msg, "content": new_parts})
    return pruned


# Backwards-compatible alias for existing callers and tests.
prune_old_images = prune_old_media


def _resolve_media_token(token: str, cwd: Path) -> Path | None:
    """Resolve one pasted path or ``file://`` URI to an existing supported media file, else None."""
    cleaned = token.strip()
    if not cleaned:
        return None
    if cleaned.startswith("file://"):
        parsed = urlparse(cleaned)
        if parsed.scheme != "file":
            return None
        cleaned = unquote(parsed.path)
        # On Windows, file:///C:/... leaves a leading slash before drive letter.
        if len(cleaned) >= 3 and cleaned[0] == "/" and cleaned[2] == ":":
            cleaned = cleaned[1:]
    if (len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"')):
        cleaned = cleaned[1:-1]
    if not cleaned:
        return None
    try:
        candidate = Path(cleaned).expanduser()
        if not candidate.is_absolute():
            candidate = cwd / candidate
        resolved = candidate.resolve()
    except OSError:
        return None
    if not resolved.is_file():
        return None
    if resolved.suffix.lower() not in MEDIA_MIME_TYPES:
        return None
    return resolved


def parse_pasted_media_paths(text: str, cwd: Path) -> list[Path] | None:
    """Parse a bracketed-paste payload into existing local media files, or None for normal text.

    Handles both terminal drag-and-drop and file-manager ``Ctrl+C`` -> ``Ctrl+Shift+V``:
    - ``file:///...`` URIs (single or newline-separated)
    - Shell-quoted / backslash-escaped paths (``'/a/b c.mp4'``, ``/a/b\\ c.mp4``)
    - Raw newline-separated paths with spaces

    Returns ``None`` unless *every* non-empty token resolves to an existing supported media file,
    so regular code/prose pastes are never altered.
    """
    stripped = text.strip()
    if not stripped:
        return None

    # 1. Try newline-separated lines first (common when copying multiple files from a file manager).
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if len(lines) > 1:
        resolved_lines = [_resolve_media_token(ln, cwd) for ln in lines]
        if all(p is not None for p in resolved_lines):
            return [p for p in resolved_lines if p is not None]

    # 2. Try the whole payload as a single raw path (handles unquoted paths with spaces).
    single = _resolve_media_token(stripped, cwd)
    if single is not None:
        return [single]

    # 3. Try shell-tokenized paths (handles drag-and-drop: `'/a/b.png' '/c/d.mp4'` or `/a/my\ pic.png`).
    try:
        tokens = shlex.split(stripped)
    except ValueError:
        return None
    if not tokens:
        return None
    resolved_tokens = [_resolve_media_token(tok, cwd) for tok in tokens]
    if all(p is not None for p in resolved_tokens):
        return [p for p in resolved_tokens if p is not None]
    return None


def format_media_mention(path: Path, cwd: Path) -> str:
    """Format ``path`` as ``@rel_or_abs`` (quoting with ``@"..."`` if it contains spaces)."""
    try:
        display = str(path.resolve().relative_to(cwd.resolve()))
    except ValueError:
        display = str(path.resolve())
    if any(ch.isspace() for ch in display) or any(ch in display for ch in "()[]\"'"):
        escaped = display.replace('"', '\\"')
        return f'@"{escaped}"'
    return f"@{display}"


def rewrite_pasted_media_paths(text: str, cwd: Path) -> tuple[str, list[Path]] | None:
    """If ``text`` is a paste of local media file path(s), return ``(mention_text, paths)``."""
    paths = parse_pasted_media_paths(text, cwd)
    if not paths:
        return None
    mentions = " ".join(format_media_mention(p, cwd) for p in paths) + " "
    return mentions, paths
