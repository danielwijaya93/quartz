"""Provider, model, credential, and reasoning-effort registry."""

from __future__ import annotations

import json
import os
import sys
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from quartz._cache import TTLCache

if TYPE_CHECKING:
    from quartz.providers.base import LLMProvider

from quartz.auth.store import (
    ApiKeyCredentials as ApiKeyCredentials,
)
from quartz.auth.store import (
    delete_provider_auth as delete_provider_auth,
)
from quartz.auth.store import (
    list_logged_in_providers as list_logged_in_providers,
)
from quartz.auth.store import (
    load_provider_auth,
)
from quartz.auth.store import (
    save_provider_auth as save_provider_auth,
)
from quartz.providers.catalog import (
    DEFAULT_CONTEXT_TOKENS as DEFAULT_CONTEXT_TOKENS,
)
from quartz.providers.catalog import (
    MODEL_CONTEXT_TOKENS as MODEL_CONTEXT_TOKENS,
)
from quartz.providers.catalog import (
    PROVIDERS as PROVIDERS,
)
from quartz.providers.catalog import (
    ProviderSpec as ProviderSpec,
)
from quartz.settings import config_file_path, update_config_json


def _quartz_user_agent() -> str:
    from quartz import get_version

    return f"quartz/{get_version()}"


def provider_request_headers(provider: str, *, session_id: str | None = None) -> dict[str, str]:
    """Extra request headers a provider asks clients to send.

    OpenCode Go monitors traffic for abuse that degrades shared capacity, so it
    wants a real client User-Agent ("not a generic SDK") and a stable
    ``x-opencode-session`` per conversation for routing and prompt caching.
    Binding it to the Quartz ``session_id`` keeps cache routing stable across
    resumes too.
    """
    spec = PROVIDERS.get(provider)
    if spec is None or not spec.identify_client:
        return {}
    headers = {"User-Agent": _quartz_user_agent()}
    if spec.session_header:
        sid = session_id.strip() if isinstance(session_id, str) and session_id.strip() else uuid.uuid4().hex
        headers[spec.session_header] = f"quartz-{sid}"
    return headers


def _coerce_context_length(value: Any) -> int | None:
    """Return a positive int context length, else None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        coerced = int(value)
        return coerced if coerced > 0 else None
    if isinstance(value, str) and value.strip():
        try:
            coerced = int(value.strip())
        except ValueError:
            return None
        return coerced if coerced > 0 else None
    return None


def _extract_item_context(item: Any) -> int | None:
    if isinstance(item, dict):
        val = item.get("context_length")
        if val is None:
            val = item.get("max_context_tokens")
        if val is None:
            val = item.get("context_window")
        return _coerce_context_length(val)
    return _coerce_context_length(getattr(item, "context_length", None))


def _discovered_context_length(client: Any, model: str, provider: str = "") -> int | None:
    """Best-effort discovered ``context_length`` for ``model`` via cache or ``client``."""
    if not model:
        return None
    if provider:
        base_url = (getattr(client, "base_url", None) or "").rstrip("/")
        spec = PROVIDERS.get(provider)
        fallback_url = (spec.base_url or "").rstrip("/") if spec is not None else ""
        with _EFFORT_CACHE_LOCK:
            cached = _MODEL_DETAILS_CACHE.get((provider, base_url))
            if cached is None and not base_url and fallback_url:
                cached = _MODEL_DETAILS_CACHE.get((provider, fallback_url))
        if cached:
            for item in cached:
                item_id = item.get("id") if isinstance(item, dict) else getattr(item, "id", None)
                if item_id == model and (coerced := _extract_item_context(item)) is not None:
                    return coerced
    if client is None:
        return None
    try:
        for attr in ("list_model_details", "list_models"):
            fn = getattr(client, attr, None)
            if not callable(fn):
                continue
            items = fn()
            if not isinstance(items, (list, tuple)):
                continue
            for item in items:
                item_id = item.get("id") if isinstance(item, dict) else getattr(item, "id", None)
                if item_id == model and (coerced := _extract_item_context(item)) is not None:
                    return coerced
            if attr == "list_model_details":
                return None
    except Exception:
        return None
    return None


def resolve_context_tokens(provider: str, model: str, client: Any = None) -> int:
    """Resolve the effective context window (tokens) for (provider, model).

    Precedence: discovered ``context_length`` from the provider's /models
    metadata (when ``client`` is passed) > static MODEL_CONTEXT_TOKENS >
    ProviderSpec.default_context_tokens > 128_000.

    When no client is passed, resolution is synchronous and network-free.
    Startup callers pass the already-built client so discovery reuses the same
    /models fetch the effort discovery performs; failures fall through
    silently to the static table.
    """
    discovered = _discovered_context_length(client, model, provider=provider)
    if discovered is not None:
        return discovered
    if model in MODEL_CONTEXT_TOKENS:
        return MODEL_CONTEXT_TOKENS[model]
    spec = PROVIDERS.get(provider)
    if spec is not None:
        return spec.default_context_tokens
    return DEFAULT_CONTEXT_TOKENS


def resolve_provider_credentials(provider: str, path: Path | None = None) -> tuple[str | None, str | None, str]:
    """Resolve (api_key, base_url, source) for an API-key provider.

    Credentials are login-only: they live in ``~/.quartz/auth.json``,
    written by ``/login`` / ``quartz auth login``. Environment variables
    such as ``OPENAI_API_KEY``, ``OPENAI_BASE_URL``,
    ``DEEPSEEK_API_KEY`` and ``OPENROUTER_API_KEY`` are NOT consulted
    (they may appear in a legacy ``.env``; they are silently ignored).

    source is one of: 'auth.json' or 'none'.
    """
    spec = PROVIDERS.get(provider)
    spec_base_url = spec.base_url if spec else ""
    stored = load_provider_auth(provider, path)
    if stored is not None:
        base_url = stored.base_url or spec_base_url or None
        return stored.api_key, base_url, "auth.json"
    return None, None, "none"


_MODELS_CACHE_TTL_S = 300.0
_MODELS_CACHE: TTLCache[tuple[str, str], list[str]] = TTLCache(maxsize=64, ttl=_MODELS_CACHE_TTL_S)
_MODELS_CACHE_LOCK = threading.Lock()
_MODEL_DETAILS_CACHE: TTLCache[tuple[str, str], list[Any]] = TTLCache(maxsize=64, ttl=_MODELS_CACHE_TTL_S)


def clear_models_cache() -> None:
    """Drop cached `/models` discovery responses."""
    with _MODELS_CACHE_LOCK:
        _MODELS_CACHE.clear()
    with _EFFORT_CACHE_LOCK:
        _MODEL_DETAILS_CACHE.clear()


def _serves_chat(details: Any) -> bool:
    """True when a discovered model can answer a chat completion."""
    kind = getattr(details, "type", None)
    return not isinstance(kind, str) or kind == "chat"


def discover_models(
    provider: str,
    client: LLMProvider | None = None,
    *,
    timeout_s: float = 8.0,
    use_cache: bool = True,
) -> tuple[list[str], str | None]:
    """Discover available models for a provider.

    Returns (model_ids, error_message_or_none). Falls back to static preset models on error.
    """
    spec = PROVIDERS.get(provider)
    fallback = list(spec.models) if spec else []
    owned_client: LLMProvider | None = None
    cache_key: tuple[str, str] | None = None
    if client is None:
        api_key, base_url, _ = resolve_provider_credentials(provider)
        if not api_key:
            return fallback, "No API key configured"
        cache_key = (provider, (base_url or "").rstrip("/"))
        if use_cache:
            with _MODELS_CACHE_LOCK:
                cached = _MODELS_CACHE.get(cache_key)
            if cached is not None:
                return list(cached), None
        from quartz.providers.openai import OpenAIProvider

        owned_client = OpenAIProvider(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout_s,
            extra_headers=provider_request_headers(provider),
        )
        client = owned_client
    else:
        client_base = (getattr(client, "base_url", None) or "").rstrip("/")
        if client_base:
            cache_key = (provider, client_base)

    raw_items: list[Any] = []
    details_list: list[Any] | None = None
    try:
        list_details = getattr(client, "list_model_details", None)
        if spec is not None and spec.backend == "openai" and callable(list_details):
            # Single GET /models call populates both model IDs and per-model effort metadata.
            fetched = list_details()
            if isinstance(fetched, (list, tuple)):
                details_list = list(fetched)
                raw_items = [
                    getattr(d, "id", None) for d in details_list if not spec.chat_models_only or _serves_chat(d)
                ]
        if details_list is None:
            raw_items = list(client.list_models() or [])
    except Exception as exc:
        return fallback, str(exc)

    discovered: list[str] = []
    seen: set[str] = set()
    for mid in raw_items:
        if isinstance(mid, str) and mid.strip() and mid not in seen:
            seen.add(mid)
            discovered.append(mid.strip())

    if not discovered:
        return fallback, "Provider returned an empty model list"
    discovered.sort()
    if cache_key is not None and use_cache:
        with _MODELS_CACHE_LOCK:
            _MODELS_CACHE[cache_key] = list(discovered)
        if details_list is not None:
            with _EFFORT_CACHE_LOCK:
                _MODEL_DETAILS_CACHE[cache_key] = details_list
                for details in details_list:
                    detail_id = getattr(details, "id", None)
                    if isinstance(detail_id, str) and detail_id:
                        _EFFORT_CACHE[(provider, detail_id)] = (
                            getattr(details, "supported_efforts", None),
                            getattr(details, "default_effort", None),
                        )
    return discovered, None


# ---------------------------------------------------------------------------
# Per-model reasoning-effort discovery
# ---------------------------------------------------------------------------
# ProviderSpec.efforts is only a static fallback: providers expose the real
# levels per model. OpenRouter returns
#   reasoning: {supported_efforts: [...], default_effort: "..."}
# and DeepSeek returns
#   effort: {supported_levels: [...], default_level: "..."}
# in GET /models. We parse both shapes and cache the result per (provider, model).

_EFFORT_CACHE: TTLCache[tuple[str, str], tuple[list[str] | None, str | None]] = TTLCache(
    maxsize=256, ttl=_MODELS_CACHE_TTL_S
)
_EFFORT_CACHE_LOCK = threading.Lock()


def clear_effort_cache() -> None:
    """Drop cached effort and `/models` metadata (tests and `/model` re-discovery)."""
    with _EFFORT_CACHE_LOCK:
        _EFFORT_CACHE.clear()
        _MODEL_DETAILS_CACHE.clear()
    with _MODELS_CACHE_LOCK:
        _MODELS_CACHE.clear()


def _effort_discovery_enabled() -> bool:
    """Honour ``QUARTZ_EFFORT_DISCOVERY`` (default on) for offline/air-gapped runs."""
    raw = os.getenv("QUARTZ_EFFORT_DISCOVERY")
    if raw is None:
        return True
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def discover_model_efforts(
    provider: str,
    model: str,
    *,
    timeout_s: float = 3.0,
    use_cache: bool = True,
) -> tuple[list[str] | None, str | None]:
    """Return (supported_levels, default_level) for one model, or (None, None).

    Best effort: network failures, timeouts and missing credentials are
    swallowed so callers always fall back to static presets.
    """
    key = (provider, model)
    if use_cache:
        with _EFFORT_CACHE_LOCK:
            hit = _EFFORT_CACHE.get(key)
        if hit is not None:
            return hit

    if not _effort_discovery_enabled():
        return (None, None)

    spec = PROVIDERS.get(provider)
    result: tuple[list[str] | None, str | None] = (None, None)
    if spec is not None and spec.backend == "openai":
        api_key, base_url, _ = resolve_provider_credentials(provider)
        if api_key:
            cache_key = (provider, (base_url or "").rstrip("/"))
            details_list: list[Any] | None = None
            if use_cache:
                with _EFFORT_CACHE_LOCK:
                    details_list = _MODEL_DETAILS_CACHE.get(cache_key)

            if details_list is None:
                from quartz.providers.openai import OpenAIProvider

                try:
                    # `list_model_details` opens and closes its own sync httpx client,
                    # so the provider holds no resource that needs releasing here.
                    provider_client = OpenAIProvider(
                        api_key=api_key,
                        base_url=base_url,
                        timeout=timeout_s,
                        extra_headers=provider_request_headers(provider),
                    )
                    details_list = list(provider_client.list_model_details())
                    if use_cache:
                        with _EFFORT_CACHE_LOCK:
                            _MODEL_DETAILS_CACHE[cache_key] = details_list
                except Exception:
                    details_list = None

            if details_list is not None:
                for details in details_list:
                    if use_cache and getattr(details, "id", None):
                        with _EFFORT_CACHE_LOCK:
                            _EFFORT_CACHE.setdefault(
                                (provider, details.id),
                                (details.supported_efforts, details.default_effort),
                            )
                    if details.id == model:
                        result = (details.supported_efforts, details.default_effort)
                if use_cache:
                    with _EFFORT_CACHE_LOCK:
                        _EFFORT_CACHE[key] = result
    return result


def discovered_efforts(provider: str, model: str) -> list[str] | None:
    """Return the discovered effort levels for a model, or None when unknown."""
    levels, _ = discover_model_efforts(provider, model)
    return levels


def _find_cached_model_details(provider: str, model: str) -> Any | None:
    """Return cached ``ModelDetails`` for ``(provider, model)`` without triggering network I/O."""
    if not provider or not model:
        return None
    spec = PROVIDERS.get(provider)
    _, base_url, _ = resolve_provider_credentials(provider)
    cache_keys = [
        (provider, (base_url or "").rstrip("/")),
        (provider, (spec.base_url or "").rstrip("/") if spec is not None else ""),
    ]
    with _EFFORT_CACHE_LOCK:
        for key in cache_keys:
            cached = _MODEL_DETAILS_CACHE.get(key)
            if not cached:
                continue
            for item in cached:
                if getattr(item, "id", None) == model:
                    return item
    return None


def discovered_input_modalities(
    provider: str,
    model: str,
    *,
    allow_network: bool = False,
) -> frozenset[str] | None:
    """Return discovered input modalities (e.g. ``{"text", "image", "video", "file"}``), or None."""
    details = _find_cached_model_details(provider, model)
    if details is None and allow_network:
        discover_model_efforts(provider, model)
        details = _find_cached_model_details(provider, model)
    if details is None:
        return None
    mods = getattr(details, "input_modalities", None)
    return mods if isinstance(mods, frozenset) else None


def discovered_input_mime_types(
    provider: str,
    model: str,
    *,
    allow_network: bool = False,
) -> frozenset[str] | None:
    """Return discovered exact input MIME types (e.g. OpenCode Go), or None when unadvertised."""
    details = _find_cached_model_details(provider, model)
    if details is None and allow_network:
        discover_model_efforts(provider, model)
        details = _find_cached_model_details(provider, model)
    if details is None:
        return None
    mimes = getattr(details, "input_mime_types", None)
    return mimes if isinstance(mimes, frozenset) else None


def check_media_support(
    provider: str,
    model: str,
    modality: str,
    mime_type: str | None = None,
) -> str | None:
    """Return a warning message if ``(provider, model)`` is known not to accept this media, else None.

    Returns None when metadata has not been discovered so unknown/custom models are never blocked.
    """
    modalities = discovered_input_modalities(provider, model)
    if modalities is None:
        return None
    if modality not in modalities:
        supported = ", ".join(sorted(modalities))
        return f"Model {provider}/{model} does not advertise '{modality}' input (supported: {supported})."
    mimes = discovered_input_mime_types(provider, model)
    if mimes is not None and mime_type:
        norm = mime_type.strip().lower()
        # Treat image/jpg and image/jpeg, audio/mp3 and audio/mpeg as equivalents.
        aliases = {norm}
        if norm == "audio/mpeg":
            aliases.add("audio/mp3")
        elif norm == "audio/mp3":
            aliases.add("audio/mpeg")
        elif norm == "video/quicktime":
            aliases.add("video/mov")
        if not (aliases & mimes):
            matching = sorted(
                m
                for m in mimes
                if m.startswith(f"{modality}/")
                or (modality == "file" and "/" in m and not m.startswith(("image/", "audio/", "video/")))
            )
            detail = f" (accepted {modality} types: {', '.join(matching)})" if matching else ""
            return f"Model {provider}/{model} may not accept '{norm}'{detail}."
    return None


def policy_efforts(provider: str, model: str) -> list[str]:
    """Effort choices to present in pickers: discovered levels, else static preset."""
    levels = discovered_efforts(provider, model)
    if levels:
        return list(levels)
    spec = PROVIDERS.get(provider)
    return list(spec.efforts) if spec else []


def resolve_effort(
    provider: str,
    model: str,
    *,
    override: str | None = None,
    override_source: str = "cli",
    use_cache: bool = True,
    allow_network: bool = True,
) -> str:
    """Resolve the reasoning effort for (provider, model).

    Order: validated explicit override -> discovered default -> first discovered
    level -> static provider default. An unrecognised override warns once and
    falls back instead of sending a level the model would reject.
    """
    spec = PROVIDERS.get(provider)
    static_default = spec.default_effort if spec else ""
    if allow_network:
        levels, discovered_default = discover_model_efforts(provider, model, use_cache=use_cache)
    else:
        with _EFFORT_CACHE_LOCK:
            levels, discovered_default = _EFFORT_CACHE.get((provider, model), (None, None))

    fallback = discovered_default or (levels[0] if levels else static_default)

    requested = (override or "").strip()
    if requested:
        if levels and requested not in levels:
            print(
                f"[quartz] effort '{requested}' ({override_source}) is not supported by "
                f"{provider}/{model}; supported: {', '.join(levels)}. "
                f"Falling back to '{fallback}'.",
                file=sys.stderr,
            )
        else:
            return requested

    return fallback


def load_model_config(path: Path | None = None) -> dict[str, str]:
    cfg = path or config_file_path()
    if not cfg.is_file():
        return {}
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    for key in ("provider", "model", "effort"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()
    return out


def save_model_config(provider: str, model: str, effort: str, path: Path | None = None) -> Path:
    def _mutate(data: dict[str, Any]) -> None:
        data["provider"] = provider
        data["model"] = model
        data["effort"] = effort

    return update_config_json(_mutate, path=path)
