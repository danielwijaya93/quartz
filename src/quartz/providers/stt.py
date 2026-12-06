"""OpenRouter Speech-to-Text (STT) model discovery and audio transcription."""

from __future__ import annotations

import base64
import dataclasses
import logging
import threading
import time
from typing import Any

import httpx2

from quartz.providers.http_pool import get_shared_async_http_client
from quartz.providers.registry import PROVIDERS, resolve_provider_credentials
from quartz.settings import DEFAULT_STT_MODEL, load_settings

__all__ = [
    "MAX_AUDIO_BYTES",
    "OPENROUTER_STT_MODELS_URL",
    "SUPPORTED_AUDIO_FORMATS",
    "SttError",
    "SttModelInfo",
    "clear_stt_models_cache",
    "list_openrouter_stt_models",
    "normalize_audio_format",
    "transcribe_audio",
]

logger = logging.getLogger(__name__)

OPENROUTER_STT_MODELS_URL = "https://openrouter.ai/api/v1/audio/transcriptions/models"
MAX_AUDIO_BYTES = 25 * 1024 * 1024  # 25 MB
_MODELS_CACHE_TTL_S = 600.0

SUPPORTED_AUDIO_FORMATS: frozenset[str] = frozenset(
    {"wav", "mp3", "flac", "m4a", "mp4", "ogg", "webm", "aac", "opus"}
)

_MIME_TO_FORMAT: dict[str, str] = {
    "audio/webm": "webm",
    "video/webm": "webm",
    "audio/ogg": "ogg",
    "application/ogg": "ogg",
    "audio/opus": "opus",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "video/mp4": "mp4",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/aac": "aac",
    "audio/x-aac": "aac",
}

_FALLBACK_MODELS: tuple[dict[str, str], ...] = (
    {"id": "microsoft/mai-transcribe-2.5", "name": "Microsoft AI: MAI-Transcribe 2.5"},
    {"id": "openai/gpt-transcribe", "name": "OpenAI: GPT Transcribe"},
    {"id": "deepgram/nova-3", "name": "Deepgram: Nova-3"},
    {"id": "elevenlabs/scribe-v2", "name": "ElevenLabs: Scribe v2"},
    {"id": "google/gemini-3.5-transcribe", "name": "Google: Gemini 3.5 Transcribe"},
    {"id": "mistralai/voxtral-small-transcribe-3-0", "name": "Mistral: Voxtral Small Transcribe 3"},
)


@dataclasses.dataclass(frozen=True)
class SttModelInfo:
    """Metadata for an OpenRouter Speech-to-Text model."""

    id: str
    name: str
    description: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "name": self.name, "description": self.description}


class SttError(RuntimeError):
    """Typed error raised by Speech-to-Text operations with an HTTP status code."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


_CACHE_LOCK = threading.Lock()
_MODELS_CACHE: tuple[float, tuple[SttModelInfo, ...]] | None = None


def clear_stt_models_cache() -> None:
    """Clear the cached OpenRouter STT model catalog (for tests or manual refresh)."""
    global _MODELS_CACHE
    with _CACHE_LOCK:
        _MODELS_CACHE = None


def normalize_audio_format(
    mime_type: str | None = None,
    format_hint: str | None = None,
    filename: str | None = None,
) -> str:
    """Resolve an OpenRouter-compatible audio format token (e.g. 'webm', 'ogg', 'm4a', 'wav')."""
    if format_hint:
        cleaned = format_hint.strip().lower().lstrip(".")
        if cleaned in SUPPORTED_AUDIO_FORMATS:
            return cleaned
    if mime_type:
        base_mime = mime_type.split(";", 1)[0].strip().lower()
        mapped = _MIME_TO_FORMAT.get(base_mime)
        if mapped:
            return mapped
    if filename and "." in filename:
        ext = filename.rsplit(".", 1)[-1].strip().lower()
        if ext in SUPPORTED_AUDIO_FORMATS:
            return ext
    return "webm"


def _parse_models_payload(payload: Any) -> list[SttModelInfo]:
    raw_items = payload.get("data", payload) if isinstance(payload, dict) else payload
    if not isinstance(raw_items, list):
        return []
    out: list[SttModelInfo] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        name = str(item.get("name") or mid).strip()
        desc = str(item.get("description") or "").strip()
        out.append(SttModelInfo(id=mid, name=name, description=desc))
    return out


async def list_openrouter_stt_models(*, force_refresh: bool = False) -> list[SttModelInfo]:
    """Return available OpenRouter Speech-to-Text models, cached for 10 minutes."""
    global _MODELS_CACHE
    now = time.monotonic()
    if not force_refresh:
        with _CACHE_LOCK:
            if _MODELS_CACHE is not None and (now - _MODELS_CACHE[0]) < _MODELS_CACHE_TTL_S:
                return list(_MODELS_CACHE[1])

    try:
        client = get_shared_async_http_client(timeout=15.0)
        resp = await client.get(
            OPENROUTER_STT_MODELS_URL,
            headers={"Accept": "application/json", "X-Title": "Quartz"},
        )
        if resp.status_code == 200:
            parsed = _parse_models_payload(resp.json())
            if parsed:
                with _CACHE_LOCK:
                    _MODELS_CACHE = (now, tuple(parsed))
                return parsed
        logger.warning("OpenRouter STT models fetch returned HTTP %s", resp.status_code)
    except Exception as exc:
        logger.warning("OpenRouter STT models fetch failed: %s", exc)

    return [SttModelInfo(id=m["id"], name=m["name"]) for m in _FALLBACK_MODELS]


def _extract_error_message(resp: httpx2.Response) -> str:
    try:
        data = resp.json()
    except Exception:
        text = resp.text.strip()
        return text[:200] if text else f"HTTP {resp.status_code}"
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or err.get("detail")
            if msg:
                return str(msg)
        elif isinstance(err, str) and err.strip():
            return err.strip()
        detail = data.get("message") or data.get("detail")
        if detail:
            return str(detail)
    return f"HTTP {resp.status_code}"


async def transcribe_audio(
    audio_bytes: bytes,
    *,
    audio_format: str,
    model: str | None = None,
    language: str | None = None,
) -> dict[str, str]:
    """Transcribe raw audio bytes via OpenRouter's `/api/v1/audio/transcriptions` endpoint."""
    if not audio_bytes:
        raise SttError("Audio recording is empty.", status_code=400)
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        raise SttError("Audio recording exceeds the 25 MB limit.", status_code=413)

    fmt = audio_format.strip().lower().lstrip(".")
    if fmt not in SUPPORTED_AUDIO_FORMATS:
        raise SttError(f"Unsupported audio format: {audio_format!r}.", status_code=400)

    api_key, base_url, _source = resolve_provider_credentials("openrouter")
    if not api_key:
        raise SttError(
            "OpenRouter API key is not configured. Log in to OpenRouter in Auth settings first.",
            status_code=400,
        )

    resolved_base = (base_url or PROVIDERS["openrouter"].base_url).rstrip("/")
    resolved_model = (model or "").strip() or load_settings().stt_model or DEFAULT_STT_MODEL

    body: dict[str, Any] = {
        "model": resolved_model,
        "input_audio": {
            "data": base64.b64encode(audio_bytes).decode("ascii"),
            "format": fmt,
        },
    }
    if language and language.strip():
        body["language"] = language.strip()

    try:
        client = get_shared_async_http_client(timeout=60.0)
        resp = await client.post(
            f"{resolved_base}/audio/transcriptions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/danielwijaya93/quartz",
                "X-Title": "Quartz",
            },
            json=body,
        )
    except httpx2.TimeoutException as exc:
        raise SttError("OpenRouter transcription timed out.", status_code=504) from exc
    except Exception as exc:
        raise SttError(f"OpenRouter transcription request failed: {exc}", status_code=502) from exc

    if resp.status_code != 200:
        msg = _extract_error_message(resp)
        status = resp.status_code if 400 <= resp.status_code < 500 else 502
        raise SttError(f"OpenRouter STT error ({resp.status_code}): {msg}", status_code=status)

    try:
        data = resp.json()
    except Exception as exc:
        raise SttError("OpenRouter returned invalid JSON.", status_code=502) from exc

    text = str(data.get("text") or "").strip() if isinstance(data, dict) else ""
    return {"text": text, "model": resolved_model}
