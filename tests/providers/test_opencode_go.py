"""OpenCode Go provider wiring: spec shape, discovery parsing, and session headers.

OpenCode Go (opencode.ai/docs/console/go, checked 2026-12-06) is an
OpenAI-Chat-Completions-compatible, subscription-gated provider with no static
catalogue, so it must be discovered like OpenRouter. Its docs also ask clients to
identify themselves and send a stable per-conversation session id, which the
registry turns into request headers for this provider only.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from quartz.auth.store import save_provider_auth
from quartz.providers.openai import OpenAIProvider, parse_model_detail
from quartz.providers.registry import (
    PROVIDERS,
    provider_request_headers,
    resolve_context_tokens,
)

SPEC = PROVIDERS["opencode-go"]


def test_spec_matches_the_documented_endpoint() -> None:
    assert SPEC.backend == "openai"
    assert SPEC.auth_type == "api_key"
    assert SPEC.base_url == "https://opencode.ai/inference/go/openai/v1"
    # Discovery-only: no preset list that could go stale or probe restricted models.
    assert SPEC.models == ()
    assert SPEC.default_model == "glm-5.3"
    assert SPEC.session_header == "x-opencode-session"


def test_offline_context_fallback_covers_the_default_model() -> None:
    assert resolve_context_tokens("opencode-go", SPEC.default_model) == 1_000_000
    # Unknown Go models fall back to the spec's window, not the 128k default.
    assert resolve_context_tokens("opencode-go", "some-new-go-model") == 1_000_000


def test_request_headers_identify_the_client_and_carry_a_session() -> None:
    headers = provider_request_headers("opencode-go")
    assert headers["User-Agent"].startswith("quartz/")
    assert headers["x-opencode-session"].startswith("quartz-")
    assert provider_request_headers("opencode-go")["x-opencode-session"] != headers["x-opencode-session"]


def test_other_providers_get_no_extra_headers() -> None:
    assert provider_request_headers("openrouter") == {}
    assert provider_request_headers("openai") == {}
    assert provider_request_headers("not-a-provider") == {}


def test_client_sends_extra_headers() -> None:
    client = OpenAIProvider(
        api_key="sk-test",
        base_url=SPEC.base_url,
        extra_headers={"User-Agent": "quartz/9.9.9", "x-opencode-session": "quartz-abc"},
    )
    headers = client._headers()
    assert headers["Authorization"] == "Bearer sk-test"
    assert headers["User-Agent"] == "quartz/9.9.9"
    assert headers["x-opencode-session"] == "quartz-abc"


def test_discovery_parses_go_limits_and_effort_levels() -> None:
    details = parse_model_detail(
        {
            "id": "glm-5.3",
            "capabilities": {"reasoning": {"effort": ["low", "high", "max"]}},
            "limit": {"context": 1_000_000, "output": 131_072},
        }
    )
    assert details is not None
    assert details.supported_efforts == ["low", "high", "max"]
    assert details.context_length == 1_000_000


def test_discovery_hides_models_that_cannot_serve_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.providers import registry
    from quartz.providers.openai import OpenAIProvider

    payload = [
        {"id": "glm-5.3", "type": "chat", "limit": {"context": 1_000_000}},
        {"id": "jev-1.14", "type": "decision"},
        {"id": "text-embedding-3-small", "type": "embedding"},
    ]
    original = OpenAIProvider.list_model_details
    monkeypatch.setattr(
        OpenAIProvider, "list_model_details", lambda self: original(self, raw=payload)
    )
    monkeypatch.setattr(registry, "resolve_provider_credentials", lambda *a, **k: ("k", SPEC.base_url, "auth.json"))
    registry.clear_models_cache()

    models, err = registry.discover_models("opencode-go", use_cache=False)
    assert err is None
    assert models == ["glm-5.3"]
    # Untyped catalogues (OpenRouter/OpenAI) keep every discovered model.
    assert registry._serves_chat(type("D", (), {"type": None})()) is True


def test_build_provider_wires_the_go_headers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from quartz.providers import selection

    monkeypatch.setenv("QUARTZ_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("QUARTZ_EFFORT_DISCOVERY", "0")
    save_provider_auth("opencode-go", "go-key")

    client, provider, model, _effort = selection.build_provider("opencode-go")
    try:
        assert provider == "opencode-go"
        assert model == SPEC.default_model
        assert client.base_url == SPEC.base_url  # type: ignore[attr-defined]
        headers: dict[str, str] = client._headers()  # type: ignore[attr-defined]
        assert headers["User-Agent"].startswith("quartz/")
        assert "x-opencode-session" in headers
    finally:
        asyncio.run(client.aclose())  # type: ignore[attr-defined]
