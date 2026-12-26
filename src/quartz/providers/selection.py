"""Which provider to talk to, and whether its credentials are in place.

`build_provider` is the single place that turns "auto" (or an explicit provider)
plus the saved config, environment and stored credentials into a live
`LLMProvider`; the two status helpers describe what `/login` and `quartz auth
status` show next to each provider. The interactive flows that *collect* those
credentials are UI and live in `quartz.tui.provider_setup`; the CLI subcommand and
the TUI both build their clients from here.
"""

from __future__ import annotations

import os

from quartz.errors import CredentialError, EndpointConfigError
from quartz.providers.base import LLMProvider, ProviderCapabilities
from quartz.providers.registry import (
    PROVIDERS,
    list_logged_in_providers,
    load_model_config,
    provider_request_headers,
    resolve_effort,
    resolve_provider_credentials,
)

__all__ = ["_provider_ready", "_provider_status_label", "build_provider", "resolve_provider_selection"]


def _provider_ready(provider: str) -> bool:
    if provider not in PROVIDERS:
        return False
    api_key, _, _ = resolve_provider_credentials(provider)
    return bool(api_key)


def _provider_status_label(provider: str) -> str:
    _, _, source = resolve_provider_credentials(provider)
    if source == "auth.json":
        return "logged in • api key"
    return "not configured • api key"


def resolve_provider_selection(
    provider: str = "auto",
    model_override: str | None = None,
    effort_override: str | None = None,
    *,
    allow_network: bool = True,
    session_provider: str | None = None,
    session_model: str | None = None,
    session_effort: str | None = None,
) -> tuple[str, str, str]:
    """Resolve (provider_name, model, effort) without instantiating a client.

    Precedence (below the explicit provider/model/effort arguments): the
    resuming session's own persisted triple, then the saved global default in
    config, then ``MODEL``/``EFFORT`` env, then the provider's defaults. The
    session triple only applies under ``provider == "auto"`` and only while its
    provider is still logged in -- a logged-out session falls through to the
    same auto-selection as a fresh start rather than failing.
    """
    logged_in = list_logged_in_providers()
    logged_in_set = set(logged_in)
    saved = load_model_config()
    env_model = model_override or os.getenv("MODEL")

    if provider == "auto":
        saved_provider = saved.get("provider")
        if session_provider in PROVIDERS and session_provider in logged_in_set:
            chosen_provider = session_provider
        elif saved_provider in PROVIDERS and saved_provider in logged_in_set:
            chosen_provider = saved_provider
        elif any(p in PROVIDERS for p in logged_in):
            chosen_provider = next(p for p in PROVIDERS if p in logged_in)
        else:
            chosen_provider = "deepseek"
    elif provider in PROVIDERS:
        chosen_provider = provider
    else:
        raise EndpointConfigError(f"Unknown provider '{provider}'.")

    spec = PROVIDERS[chosen_provider]
    if model_override:
        model = model_override
    elif provider == "auto" and session_provider == chosen_provider and session_model:
        model = session_model
    elif provider == "auto" and saved.get("provider") == chosen_provider and saved.get("model"):
        model = saved["model"]
    elif env_model and (spec.backend == "openai" or env_model in spec.models):
        model = env_model
    else:
        model = spec.default_model

    # Effort: explicit override / saved / env wins when the (discovered) model
    # supports it; otherwise fall back to the model's own default. Levels differ
    # per model (e.g. OpenRouter exposes max/xhigh/minimal on some models only).
    requested_effort: str | None
    effort_source: str
    if effort_override:
        requested_effort, effort_source = effort_override, "--effort"
    elif provider == "auto" and session_provider == chosen_provider and session_effort:
        requested_effort, effort_source = session_effort, "session"
    elif provider == "auto" and saved.get("provider") == chosen_provider and saved.get("effort"):
        requested_effort, effort_source = saved["effort"], "saved config"
    elif os.getenv("EFFORT"):
        requested_effort, effort_source = os.getenv("EFFORT"), "EFFORT env"
    else:
        requested_effort, effort_source = None, "default"
    effort = resolve_effort(
        chosen_provider,
        model,
        override=requested_effort,
        override_source=effort_source,
        allow_network=allow_network,
    )
    return chosen_provider, model, effort


def build_provider(
    provider: str = "auto",
    model_override: str | None = None,
    effort_override: str | None = None,
    *,
    shared_http: bool = False,
    allow_network: bool = True,
    session_id: str | None = None,
    session_provider: str | None = None,
    session_model: str | None = None,
    session_effort: str | None = None,
) -> tuple[LLMProvider, str, str, str]:
    """Instantiate an LLMProvider, returning (client, provider_name, model, effort).

    Raises EndpointConfigError for unknown providers and CredentialError when
    required credentials are missing.
    """
    chosen_provider, model, effort = resolve_provider_selection(
        provider=provider,
        model_override=model_override,
        effort_override=effort_override,
        allow_network=allow_network,
        session_provider=session_provider,
        session_model=session_model,
        session_effort=session_effort,
    )
    api_key, base_url, _ = resolve_provider_credentials(chosen_provider)
    if not api_key:
        if provider == "auto" and not list_logged_in_providers():
            raise CredentialError(
                "No provider credentials configured yet. "
                "Run `quartz setup` (or `quartz auth login`) in an interactive terminal."
            )
        raise CredentialError(
            f"No credentials found for '{chosen_provider}'. "
            f"Run `/login {chosen_provider}` or `quartz auth login {chosen_provider}`."
        )
    if chosen_provider == "custom" and not base_url:
        raise EndpointConfigError(
            "Custom provider requires a base_url. Re-run `/login custom` or `quartz auth login custom`."
        )
    from quartz.providers.openai import OpenAIProvider

    spec = PROVIDERS.get(chosen_provider)
    caps = ProviderCapabilities(video_as_file=bool(spec and spec.video_as_file))
    client = OpenAIProvider(
        api_key=api_key,
        base_url=base_url,
        capabilities=caps,
        shared_http=shared_http,
        extra_headers=provider_request_headers(chosen_provider, session_id=session_id),
    )
    return client, chosen_provider, model, effort
