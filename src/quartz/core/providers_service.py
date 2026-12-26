"""Frontend-facing facade for provider catalog, auth status, and model discovery.

Front ends (`tui/`, future transports) talk to `core/` rather than reaching into
`quartz.providers.*` or `quartz.auth.*` directly.
"""

from __future__ import annotations

from quartz.auth.store import auth_file_path, load_provider_auth
from quartz.providers.registry import (
    PROVIDERS,
    check_media_support,
    delete_provider_auth,
    discover_models,
    discovered_input_modalities,
    list_logged_in_providers,
    load_model_config,
    policy_efforts,
    resolve_effort,
    save_model_config,
    save_provider_auth,
)
from quartz.providers.selection import _provider_ready, _provider_status_label

__all__ = [
    "PROVIDERS",
    "auth_file_path",
    "check_media_support",
    "delete_provider_auth",
    "discover_models",
    "discovered_input_modalities",
    "is_provider_ready",
    "list_logged_in_providers",
    "load_model_config",
    "policy_efforts",
    "provider_status_label",
    "resolve_effort",
    "save_model_config",
    "save_provider_auth",
    "saved_provider_base_url",
]


def is_provider_ready(provider: str) -> bool:
    """Return True if *provider* has usable stored credentials."""
    return _provider_ready(provider)


def provider_status_label(provider: str) -> str:
    """Return a short human-readable auth status label for *provider*."""
    return _provider_status_label(provider)


def saved_provider_base_url(provider: str) -> str:
    """Return the stored custom base_url for *provider*, or empty string."""
    stored = load_provider_auth(provider)
    return (stored.base_url or "") if stored is not None else ""
