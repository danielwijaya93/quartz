"""Static provider catalog and offline per-model context-window table."""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass(frozen=True)
class ProviderSpec:
    """Static metadata and defaults for a supported model provider."""

    label: str
    backend: str
    models: tuple[str, ...] = ()
    efforts: tuple[str, ...] = ("low", "medium", "high")
    default_model: str = ""
    default_effort: str = "medium"
    base_url: str = ""
    # Credentials are login-only (auth.json); there is deliberately no
    # env_key field. See resolve_provider_credentials().
    default_context_tokens: int = 128_000
    # Some providers police traffic by client identity and route/cache by a
    # per-conversation session id (OpenCode Go). Empty means plain requests.
    identify_client: bool = False
    session_header: str = ""
    # Some catalogues mix chat with decision/embedding models that cannot serve
    # a chat completion; only offer the ones a conversation can actually use.
    chat_models_only: bool = False
    # OpenCode Go rejects OpenRouter's `type: "video_url"` as "not portable"
    # and expects video data URLs wrapped in `type: "file"` instead.
    video_as_file: bool = False


PROVIDERS: dict[str, ProviderSpec] = {
    "openrouter": ProviderSpec(
        label="OpenRouter (API Key)",
        backend="openai",
        base_url="https://openrouter.ai/api/v1",
        models=(
            "anthropic/claude-sonnet-4",
            "openai/gpt-4.1",
            "google/gemini-2.5-flash",
        ),
        efforts=("low", "medium", "high"),
        default_model="anthropic/claude-sonnet-4",
        default_effort="medium",
    ),
    # OpenCode Go is subscription-gated with no static catalogue: models come
    # from GET /v1/models (like OpenRouter), and the plan's live catalogue is
    # the only source of truth for what a key can reach.
    "opencode-go": ProviderSpec(
        label="OpenCode Go (API Key)",
        backend="openai",
        base_url="https://opencode.ai/inference/go/openai/v1",
        models=(),
        efforts=("low", "medium", "high", "max"),
        default_model="glm-5.3",
        default_effort="medium",
        default_context_tokens=1_000_000,
        identify_client=True,
        session_header="x-opencode-session",
        chat_models_only=True,
        video_as_file=True,
    ),
    "openai": ProviderSpec(
        label="OpenAI (API Key)",
        backend="openai",
        base_url="https://api.openai.com/v1",
        models=("gpt-4.1", "gpt-4.1-mini", "o4-mini", "o3"),
        efforts=("low", "medium", "high"),
        default_model="gpt-4.1",
        default_effort="medium",
    ),
    "deepseek": ProviderSpec(
        label="DeepSeek (API Key)",
        backend="openai",
        base_url="https://api.deepseek.com",
        models=("deepseek-chat", "deepseek-reasoner", "deepseek-flash"),
        efforts=("low", "high", "max"),
        default_model="deepseek-flash",
        default_effort="high",
    ),
    "custom": ProviderSpec(
        label="Custom OpenAI-Compatible (API Key)",
        backend="openai",
        base_url="",
        models=(),
        efforts=("low", "medium", "high"),
        default_model="gpt-4.1",
        default_effort="medium",
    ),
}


# Static per-model context windows (total tokens, input + output).
# Verify against provider docs. Discovery via /models (``context_length``)
# takes precedence when available; these entries are the offline fallback.
MODEL_CONTEXT_TOKENS: dict[str, int] = {
    "gpt-4.1": 1_047_576,
    "gpt-4.1-mini": 1_047_576,
    "o3": 200_000,
    "o4-mini": 200_000,
    "anthropic/claude-sonnet-4": 200_000,
    "openai/gpt-4.1": 1_047_576,
    "google/gemini-2.5-flash": 1_048_576,
    "gemini-3.8-flash": 1_048_576,
    "gemini-3.8-flash-medium": 1_048_576,
    "gemini-3.8-flash-high": 1_048_576,
    "gemini-3.8-flash-low": 1_048_576,
    "gemini-3-flash": 1_048_576,
    "gemini-2.5-pro": 1_048_576,
    "gemini-2.5-flash": 1_048_576,
    # Legacy DeepSeek V3-era ids (the direct API no longer serves them).
    "deepseek-chat": 64_000,
    "deepseek-reasoner": 64_000,
    # Direct DeepSeek API /models (verified 2026-11-20) reports
    # context_window=1048576 for deepseek-flash (DeepSeek-V4.1-Flash).
    "deepseek-flash": 1_048_576,
    "deepseek-v4-pro": 1_048_576,
    # OpenCode Go default model; live discovery reports limit.context=1_000_000.
    "glm-5.3": 1_000_000,
    "deepseek/deepseek-chat": 163_840,
    "deepseek/deepseek-flash": 163_840,
    "meta/muse-ember": 1_048_576,
}

DEFAULT_CONTEXT_TOKENS = 128_000
