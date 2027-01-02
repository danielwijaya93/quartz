"""Pure multimodal media validation, loading, wire conversion, and data-URL parsing (Layer 0 leaf module)."""

from __future__ import annotations

import base64
import dataclasses
import importlib
import io
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

MediaModality = Literal["image", "audio", "video", "file"]

IMAGE_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".heic": "image/heic",
    ".heif": "image/heif",
}

AUDIO_MIME_TYPES: dict[str, str] = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/m4a",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".opus": "audio/opus",
}

VIDEO_MIME_TYPES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg",
    ".3gp": "video/3gpp",
}

# Binary document formats that multimodal chat models ingest natively via `type: "file"`.
# Plain text/code files (.py, .md, .txt, .json, ...) stay text references rather than
# base64 attachments.
FILE_MIME_TYPES: dict[str, str] = {
    ".pdf": "application/pdf",
}

MEDIA_MIME_TYPES: dict[str, str] = {
    **IMAGE_MIME_TYPES,
    **AUDIO_MIME_TYPES,
    **VIDEO_MIME_TYPES,
    **FILE_MIME_TYPES,
}

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_VIDEO_BYTES = 50 * 1024 * 1024
MAX_FILE_BYTES = 32 * 1024 * 1024

MAX_MEDIA_BYTES: dict[MediaModality, int] = {
    "image": MAX_IMAGE_BYTES,
    "audio": MAX_AUDIO_BYTES,
    "video": MAX_VIDEO_BYTES,
    "file": MAX_FILE_BYTES,
}

# Best-effort image optimization thresholds (only applied when Pillow is available).
MAX_IMAGE_DIMENSION = 2048
IMAGE_OPTIMIZE_THRESHOLD_BYTES = 2 * 1024 * 1024

_AUDIO_FORMAT_BY_MIME: dict[str, str] = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/m4a": "m4a",
    "audio/mp4": "m4a",
    "audio/ogg": "ogg",
    "audio/flac": "flac",
    "audio/aac": "aac",
    "audio/opus": "opus",
    "audio/webm": "webm",
}

_VIDEO_EXT_BY_MIME: dict[str, str] = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/mov": ".mov",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "video/x-msvideo": ".avi",
    "video/avi": ".avi",
    "video/mpeg": ".mpeg",
    "video/mpg": ".mpg",
    "video/3gpp": ".3gp",
}


def modality_for_mime(mime: str) -> MediaModality:
    """Map a MIME type to one of ``image``, ``audio``, ``video``, or ``file``."""
    lowered = mime.strip().lower()
    if lowered.startswith("image/"):
        return "image"
    if lowered.startswith("audio/"):
        return "audio"
    if lowered.startswith("video/"):
        return "video"
    return "file"


def audio_format_for_mime(mime: str, label: str = "") -> str:
    """Resolve the OpenAI/OpenRouter ``input_audio.format`` string from a MIME type or filename."""
    lowered = mime.strip().lower()
    if lowered in _AUDIO_FORMAT_BY_MIME:
        return _AUDIO_FORMAT_BY_MIME[lowered]
    suffix = Path(label).suffix.lower().lstrip(".")
    if suffix:
        return suffix
    if "/" in lowered:
        return lowered.split("/", 1)[1]
    return "wav"


@dataclasses.dataclass(frozen=True)
class MediaAttachment:
    """An encoded multimodal attachment (image, audio, video, or file) for a user message."""

    mime_type: str
    data_b64: str
    label: str = "image"
    modality: MediaModality | None = None
    detail: str | None = None

    def __post_init__(self) -> None:
        if self.modality is None:
            object.__setattr__(self, "modality", modality_for_mime(self.mime_type))

    @property
    def resolved_modality(self) -> MediaModality:
        return self.modality or modality_for_mime(self.mime_type)

    def to_openai_part(self) -> dict[str, Any]:
        """Serialize into the canonical OpenAI/OpenRouter chat-completions content part."""
        mod = self.resolved_modality
        if mod == "image":
            img_obj: dict[str, Any] = {
                "url": f"data:{self.mime_type};base64,{self.data_b64}",
            }
            if self.detail:
                img_obj["detail"] = self.detail
            return {"type": "image_url", "image_url": img_obj}
        if mod == "audio":
            return {
                "type": "input_audio",
                "input_audio": {
                    "data": self.data_b64,
                    "format": audio_format_for_mime(self.mime_type, self.label),
                },
            }
        if mod == "video":
            return {
                "type": "video_url",
                "video_url": {"url": f"data:{self.mime_type};base64,{self.data_b64}"},
            }
        return {
            "type": "file",
            "file": {
                "filename": self.label or "document.pdf",
                "file_data": f"data:{self.mime_type};base64,{self.data_b64}",
            },
        }


# Backwards-compatible alias for existing image callers and tests.
ImageAttachment = MediaAttachment


_MAGIC_CHECKS: dict[str, Callable[[bytes], bool]] = {
    "image/png": lambda raw: raw.startswith(b"\x89PNG\r\n\x1a\n"),
    "image/jpeg": lambda raw: raw.startswith(b"\xff\xd8\xff"),
    "image/gif": lambda raw: raw[:6] in (b"GIF87a", b"GIF89a"),
    "image/webp": lambda raw: raw[:4] == b"RIFF" and raw[8:12] == b"WEBP",
    "image/bmp": lambda raw: raw.startswith(b"BM"),
    "application/pdf": lambda raw: raw.startswith(b"%PDF-"),
    "audio/wav": lambda raw: raw[:4] == b"RIFF" and raw[8:12] == b"WAVE",
    "audio/flac": lambda raw: raw.startswith(b"fLaC"),
    "audio/ogg": lambda raw: raw.startswith(b"OggS"),
}


def validate_image_bytes(raw: bytes, mime: str, label: str = "image") -> None:
    """Raise ValueError when ``raw`` is empty, oversized, or lacks the magic bytes for ``mime``."""
    validate_media_bytes(raw, mime, label=label, max_bytes=MAX_IMAGE_BYTES)


def validate_media_bytes(
    raw: bytes,
    mime: str,
    label: str = "media",
    *,
    max_bytes: int | None = None,
) -> None:
    """Raise ValueError when ``raw`` is empty, oversized, or fails magic-byte validation."""
    mod = modality_for_mime(mime)
    limit = max_bytes if max_bytes is not None else MAX_MEDIA_BYTES[mod]
    kind = "Image" if mod == "image" else mod.capitalize()
    if not raw:
        raise ValueError(f"{kind} is empty: {label}")
    if len(raw) > limit:
        raise ValueError(f"{kind} too large ({len(raw)} bytes, max {limit}): {label}")
    check = _MAGIC_CHECKS.get(mime)
    if check is not None and not check(raw):
        noun = "image" if mod == "image" else "file"
        raise ValueError(f"File content is not a valid {mime} {noun}: {label}")


def _maybe_optimize_image(raw: bytes, mime: str) -> tuple[bytes, str]:
    """Best-effort downscale/recompress large images when Pillow is installed.

    Skips animated GIFs, small images within ``MAX_IMAGE_DIMENSION`` and
    ``IMAGE_OPTIMIZE_THRESHOLD_BYTES``, and gracefully falls back to ``(raw, mime)``
    whenever Pillow is absent or cannot decode the payload.
    """
    if mime == "image/gif":
        return raw, mime
    try:
        pil_image = importlib.import_module("PIL.Image")
        pil_image_ops = importlib.import_module("PIL.ImageOps")
    except ImportError:
        return raw, mime

    try:
        with pil_image.open(io.BytesIO(raw)) as img:
            width, height = img.size
            needs_resize = max(width, height) > MAX_IMAGE_DIMENSION
            needs_recompress = len(raw) > IMAGE_OPTIMIZE_THRESHOLD_BYTES
            if not needs_resize and not needs_recompress:
                return raw, mime

            img = pil_image_ops.exif_transpose(img)
            if needs_resize:
                img.thumbnail(
                    (MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION),
                    pil_image.Resampling.LANCZOS,
                )

            has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
            buf = io.BytesIO()
            if has_alpha:
                img.save(buf, format="PNG", optimize=True)
                out_mime = "image/png"
            else:
                if img.mode != "RGB":
                    img = img.convert("RGB")
                img.save(buf, format="JPEG", quality=85, optimize=True)
                out_mime = "image/jpeg"
            candidate = buf.getvalue()
            if candidate and (needs_resize or len(candidate) < len(raw)):
                return candidate, out_mime
    except Exception:
        return raw, mime
    return raw, mime


def load_image_file(path: Path, *, detail: str | None = None) -> ImageAttachment:
    """Read an image file from disk, validate it, optionally optimize it, and base64-encode it."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Image file not found: {path}")
    mime = IMAGE_MIME_TYPES.get(resolved.suffix.lower())
    if not mime:
        supported = ", ".join(sorted(IMAGE_MIME_TYPES))
        raise ValueError(f"Unsupported image format '{resolved.suffix}'. Supported: {supported}")
    if resolved.stat().st_size > MAX_IMAGE_BYTES:
        raise ValueError(f"Image too large (max {MAX_IMAGE_BYTES} bytes): {path}")
    raw = resolved.read_bytes()
    validate_image_bytes(raw, mime, resolved.name)
    raw, mime = _maybe_optimize_image(raw, mime)
    return MediaAttachment(
        mime_type=mime,
        data_b64=base64.b64encode(raw).decode("ascii"),
        label=resolved.name,
        modality="image",
        detail=detail,
    )


def load_media_file(path: Path, *, detail: str | None = None) -> MediaAttachment:
    """Read any supported media file (image, audio, video, or PDF), validate, and base64-encode it."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Media file not found: {path}")
    suffix = resolved.suffix.lower()
    mime = MEDIA_MIME_TYPES.get(suffix)
    if not mime:
        supported = ", ".join(sorted(MEDIA_MIME_TYPES))
        raise ValueError(f"Unsupported media format '{resolved.suffix}'. Supported: {supported}")
    mod = modality_for_mime(mime)
    if mod == "image":
        return load_image_file(resolved, detail=detail)
    limit = MAX_MEDIA_BYTES[mod]
    if resolved.stat().st_size > limit:
        raise ValueError(f"{mod.capitalize()} too large (max {limit} bytes): {path}")
    raw = resolved.read_bytes()
    validate_media_bytes(raw, mime, resolved.name, max_bytes=limit)
    return MediaAttachment(
        mime_type=mime,
        data_b64=base64.b64encode(raw).decode("ascii"),
        label=resolved.name,
        modality=mod,
    )


def parse_data_url(url: str) -> tuple[str, str] | None:
    """Parse a ``data:<mime>;base64,<data>`` URI into ``(mime_type, base64_data)``."""
    if not url.startswith("data:") or ";base64," not in url:
        return None
    header, b64_data = url.split(";base64,", 1)
    mime = header[len("data:") :].strip()
    if not mime or not b64_data:
        return None
    return mime, b64_data


def media_part_modality(part: Mapping[str, Any]) -> MediaModality | None:
    """Return the modality of a multimodal content part dict, or ``None`` for text/other."""
    ptype = part.get("type")
    if ptype in ("image_url", "image") or "image_url" in part or "inlineData" in part:
        return "image"
    if ptype == "input_audio" or "input_audio" in part:
        return "audio"
    if ptype == "video_url" or "video_url" in part:
        return "video"
    if ptype == "file" or "file" in part:
        file_obj = part.get("file")
        if isinstance(file_obj, Mapping):
            parsed = parse_data_url(str(file_obj.get("file_data") or ""))
            if parsed is not None:
                return modality_for_mime(parsed[0])
        return "file"
    return None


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


def video_part_to_file_part(part: Mapping[str, Any]) -> dict[str, Any]:
    """Convert an OpenRouter-style ``video_url`` content part into a portable ``file`` part.

    OpenCode Go rejects ``type: "video_url"`` with ``content type video_url is not portable``
    and accepts ``type: "file"`` carrying ``file_data: "data:video/mp4;base64,..."``.
    """
    video_obj = part.get("video_url")
    url = video_obj.get("url", "") if isinstance(video_obj, Mapping) else ""
    filename = "video.mp4"
    parsed = parse_data_url(str(url))
    if parsed is not None:
        ext = _VIDEO_EXT_BY_MIME.get(parsed[0].lower(), ".mp4")
        filename = f"video{ext}"
    return {
        "type": "file",
        "file": {
            "filename": filename,
            "file_data": str(url),
        },
    }
