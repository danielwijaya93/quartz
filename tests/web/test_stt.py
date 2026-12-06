"""Tests for OpenRouter Speech-to-Text provider and web routes."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from quartz.providers import stt
from quartz.settings import DEFAULT_STT_MODEL, load_settings, save_settings
from quartz.web.app import create_app


class _FakeAsyncClient:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def get(self, url: str, **kwargs: Any) -> httpx2.Response:
        self.calls.append({"method": "GET", "url": url, **kwargs})
        return self._handler("GET", url, kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx2.Response:
        self.calls.append({"method": "POST", "url": url, **kwargs})
        return self._handler("POST", url, kwargs)


def test_normalize_audio_format() -> None:
    assert stt.normalize_audio_format("audio/webm;codecs=opus") == "webm"
    assert stt.normalize_audio_format("audio/ogg;codecs=opus") == "ogg"
    assert stt.normalize_audio_format("audio/mp4") == "m4a"
    assert stt.normalize_audio_format("audio/mpeg") == "mp3"
    assert stt.normalize_audio_format("audio/x-wav") == "wav"
    assert stt.normalize_audio_format(None, format_hint=".FLAC") == "flac"
    assert stt.normalize_audio_format(None, filename="clip.aac") == "aac"
    assert stt.normalize_audio_format("application/octet-stream") == "webm"


def test_settings_default_and_save_stt_model(tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    loaded = load_settings(cfg)
    assert loaded.stt_model == DEFAULT_STT_MODEL == "microsoft/mai-transcribe-2.5"

    save_settings(loaded.__class__(stt_model="deepgram/nova-3"), cfg)
    reloaded = load_settings(cfg)
    assert reloaded.stt_model == "deepgram/nova-3"


@pytest.mark.asyncio
async def test_list_openrouter_stt_models_caches_and_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    stt.clear_stt_models_cache()
    calls = 0

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(
            200,
            json={
                "data": [
                    {"id": "microsoft/mai-transcribe-2.5", "name": "Microsoft AI: MAI-Transcribe 2.5"},
                    {"id": "openai/gpt-transcribe", "name": "OpenAI: GPT Transcribe"},
                ]
            },
        )

    fake = _FakeAsyncClient(handler)
    monkeypatch.setattr(stt, "get_shared_async_http_client", lambda timeout=None: fake)

    first = await stt.list_openrouter_stt_models()
    second = await stt.list_openrouter_stt_models()
    assert len(first) == 2
    assert first[0].id == "microsoft/mai-transcribe-2.5"
    assert second == first
    assert calls == 1

    # Force refresh on error falls back cleanly without crashing.
    stt.clear_stt_models_cache()

    def err_handler(method: str, url: str, kwargs: dict[str, Any]) -> httpx2.Response:
        return httpx2.Response(503, text="Service Unavailable")

    monkeypatch.setattr(stt, "get_shared_async_http_client", lambda timeout=None: _FakeAsyncClient(err_handler))
    fallback = await stt.list_openrouter_stt_models(force_refresh=True)
    assert any(m.id == "microsoft/mai-transcribe-2.5" for m in fallback)


@pytest.mark.asyncio
async def test_transcribe_audio_success_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    # Missing credentials
    monkeypatch.setattr(stt, "resolve_provider_credentials", lambda provider: (None, None, "none"))
    with pytest.raises(stt.SttError) as exc_info:
        await stt.transcribe_audio(b"abc", audio_format="webm")
    assert exc_info.value.status_code == 400
    assert "OpenRouter API key" in str(exc_info.value)

    # Empty audio
    monkeypatch.setattr(
        stt,
        "resolve_provider_credentials",
        lambda provider: ("sk-or-test", "https://openrouter.ai/api/v1", "auth.json"),
    )
    with pytest.raises(stt.SttError) as exc_empty:
        await stt.transcribe_audio(b"", audio_format="webm")
    assert exc_empty.value.status_code == 400

    # Unsupported format
    with pytest.raises(stt.SttError) as exc_fmt:
        await stt.transcribe_audio(b"abc", audio_format="exe")
    assert exc_fmt.value.status_code == 400

    # Happy path
    captured: dict[str, Any] = {}

    def ok_handler(method: str, url: str, kwargs: dict[str, Any]) -> httpx2.Response:
        captured["url"] = url
        captured["headers"] = kwargs.get("headers")
        captured["json"] = kwargs.get("json")
        return httpx2.Response(200, json={"text": "  hello quartz  "})

    monkeypatch.setattr(stt, "get_shared_async_http_client", lambda timeout=None: _FakeAsyncClient(ok_handler))
    res = await stt.transcribe_audio(b"fake-audio", audio_format="webm", model="microsoft/mai-transcribe-2.5")
    assert res == {"text": "hello quartz", "model": "microsoft/mai-transcribe-2.5"}
    assert captured["url"] == "https://openrouter.ai/api/v1/audio/transcriptions"
    assert captured["headers"]["Authorization"] == "Bearer sk-or-test"
    assert captured["json"]["model"] == "microsoft/mai-transcribe-2.5"
    assert captured["json"]["input_audio"]["format"] == "webm"
    assert base64.b64decode(captured["json"]["input_audio"]["data"]) == b"fake-audio"

    # Upstream error surfaces message
    def fail_handler(method: str, url: str, kwargs: dict[str, Any]) -> httpx2.Response:
        return httpx2.Response(402, json={"error": {"message": "Insufficient credits"}})

    monkeypatch.setattr(stt, "get_shared_async_http_client", lambda timeout=None: _FakeAsyncClient(fail_handler))
    with pytest.raises(stt.SttError) as exc_up:
        await stt.transcribe_audio(b"fake-audio", audio_format="webm")
    assert exc_up.value.status_code == 402
    assert "Insufficient credits" in str(exc_up.value)


def test_stt_web_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stt.clear_stt_models_cache()
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr("quartz.providers.registry.config_file_path", lambda: cfg_path)
    monkeypatch.setattr(
        "quartz.providers.stt.resolve_provider_credentials",
        lambda provider: ("sk-or-route", "https://openrouter.ai/api/v1", "auth.json"),
    )
    monkeypatch.setattr(
        "quartz.web.routes.stt.resolve_provider_credentials",
        lambda provider: ("sk-or-route", "https://openrouter.ai/api/v1", "auth.json"),
    )

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> httpx2.Response:
        if method == "GET":
            return httpx2.Response(
                200,
                json={"data": [{"id": "microsoft/mai-transcribe-2.5", "name": "Microsoft AI: MAI-Transcribe 2.5"}]},
            )
        return httpx2.Response(200, json={"text": "transcribed from route"})

    monkeypatch.setattr(stt, "get_shared_async_http_client", lambda timeout=None: _FakeAsyncClient(handler))

    def _unused_build(sid: str | None, cwd: Path | None = None) -> tuple[Any, bool]:
        raise AssertionError("build should not be called")

    app = create_app(build=_unused_build, cwd=tmp_path, static_dir=tmp_path / "missing")
    headers: dict[str, str] = {}
    with TestClient(app) as client:
        r_models = client.get("/api/stt/models", headers=headers)
        assert r_models.status_code == 200
        body = r_models.json()
        assert body["configured"] is True
        assert body["defaultModel"] == "microsoft/mai-transcribe-2.5"
        assert body["selectedModel"] == "microsoft/mai-transcribe-2.5"
        assert body["models"][0]["id"] == "microsoft/mai-transcribe-2.5"

        # JSON base64 upload with mimeType
        r_webm = client.post(
            "/api/stt/transcribe",
            headers=headers,
            json={
                "audioBase64": base64.b64encode(b"webm-bytes").decode("ascii"),
                "mimeType": "audio/webm;codecs=opus",
            },
        )
        assert r_webm.status_code == 200
        assert r_webm.json() == {
            "ok": True,
            "text": "transcribed from route",
            "model": "microsoft/mai-transcribe-2.5",
        }

        # JSON base64 upload with explicit format
        r_wav = client.post(
            "/api/stt/transcribe",
            headers=headers,
            json={
                "audioBase64": base64.b64encode(b"wav-bytes").decode("ascii"),
                "format": "wav",
            },
        )
        assert r_wav.status_code == 200
        assert r_wav.json()["text"] == "transcribed from route"

        # Invalid base64 returns 400
        r_bad = client.post(
            "/api/stt/transcribe",
            headers=headers,
            json={"audioBase64": "!!!not-base64!!!"},
        )
        assert r_bad.status_code == 400

        # Update stt_model via /api/settings
        r_set = client.post(
            "/api/settings",
            headers=headers,
            json={"key": "stt_model", "value": "deepgram/nova-3"},
        )
        assert r_set.status_code == 200
        assert r_set.json()["values"]["sttModel"] == "deepgram/nova-3"
