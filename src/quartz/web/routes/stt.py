"""Speech-to-Text (OpenRouter) web API routes."""

from __future__ import annotations

import base64
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from quartz.providers.registry import resolve_provider_credentials
from quartz.providers.stt import (
    MAX_AUDIO_BYTES,
    SttError,
    list_openrouter_stt_models,
    normalize_audio_format,
    transcribe_audio,
)
from quartz.settings import DEFAULT_STT_MODEL, load_settings
from quartz.web.context import AppContext

__all__ = ["create_router"]

# Base64 inflates size by ~4/3; reject oversized encoded strings before decoding.
_MAX_BASE64_CHARS = ((MAX_AUDIO_BYTES + 2) // 3) * 4 + 1024


def create_router(ctx: AppContext) -> APIRouter:
    del ctx  # STT routes are stateless and read settings/credentials directly.
    router = APIRouter()

    @router.get("/api/stt/models")
    async def get_stt_models(refresh: bool = Query(default=False)) -> JSONResponse:
        models = await list_openrouter_stt_models(force_refresh=refresh)
        api_key, _base_url, _source = resolve_provider_credentials("openrouter")
        loaded = load_settings()
        return JSONResponse({
            "models": [m.to_dict() for m in models],
            "defaultModel": DEFAULT_STT_MODEL,
            "selectedModel": loaded.stt_model,
            "configured": bool(api_key),
        })

    @router.post("/api/stt/transcribe")
    async def post_stt_transcribe(request: Request) -> JSONResponse:
        try:
            payload: Any = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object."}, status_code=400)

        b64 = payload.get("audioBase64")
        if not isinstance(b64, str) or not b64.strip():
            return JSONResponse({"ok": False, "error": "Missing audioBase64."}, status_code=400)
        if len(b64) > _MAX_BASE64_CHARS:
            return JSONResponse(
                {"ok": False, "error": "Audio recording exceeds the 25 MB limit."},
                status_code=413,
            )
        try:
            audio_bytes = base64.b64decode(b64, validate=True)
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid base64 audio data."}, status_code=400)

        audio_format = normalize_audio_format(
            mime_type=str(payload.get("mimeType") or "").strip() or None,
            format_hint=str(payload.get("format") or "").strip() or None,
        )
        model = str(payload.get("model") or "").strip() or None
        language = str(payload.get("language") or "").strip() or None

        try:
            result = await transcribe_audio(
                audio_bytes,
                audio_format=audio_format,
                model=model,
                language=language,
            )
        except SttError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=exc.status_code)

        return JSONResponse({"ok": True, "text": result["text"], "model": result["model"]})

    return router
