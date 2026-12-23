"""Model, effort, and auth slash commands."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import threading
from typing import TYPE_CHECKING, Any

from quartz.core.commands.registry import COMMAND_REGISTRY, CommandResult

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

logger = logging.getLogger(__name__)

_BG_CLOSE_TASKS: set[asyncio.Task[Any]] = set()


def _close_old_client(old_client: Any) -> None:
    aclose_fn = getattr(old_client, "aclose", None)
    if callable(aclose_fn):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and not loop.is_closed():

            async def _run_aclose() -> None:
                with contextlib.suppress(Exception):
                    res = aclose_fn()
                    if inspect.isawaitable(res):
                        await res

            task = loop.create_task(_run_aclose())
            _BG_CLOSE_TASKS.add(task)
            task.add_done_callback(_BG_CLOSE_TASKS.discard)
            return

        try:
            res = aclose_fn()
            if inspect.isawaitable(res):
                asyncio.run(res)
            return
        except Exception:
            logger.debug("Failed to aclose previous client", exc_info=True)
            return

    close_fn = getattr(old_client, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            logger.debug("Failed to close previous client", exc_info=True)


__all__ = ["apply_effort_switch", "apply_model_switch", "resolve_model_arg"]


COMMAND_REGISTRY.register_terminal_only(
    "/login",
    "Log in to a provider (OAuth or API key)",
    usage="[prov]",
    immediate=True,
)
COMMAND_REGISTRY.register_terminal_only(
    "/logout",
    "Log out and remove stored provider credentials",
    usage="[prov]",
    immediate=True,
)


def resolve_model_arg(arg: str, current_provider: str) -> tuple[str, str | None, str | None]:
    """Parse a user's `/model` argument into (provider, model, effort)."""
    parts = arg.strip().split()
    if not parts:
        return current_provider, None, None

    from quartz.providers.registry import PROVIDERS
    from quartz.providers.selection import _provider_ready

    all_efforts = {"low", "medium", "high", "max", "xhigh", "minimal"}

    if parts[0].lower() in PROVIDERS:
        provider = parts[0].lower()
        rest = parts[1:]
        if not rest:
            return provider, None, None
        if len(rest) >= 2 and rest[-1].lower() in all_efforts:
            return provider, " ".join(rest[:-1]), rest[-1].lower()
        return provider, " ".join(rest), None

    if len(parts) >= 2 and parts[-1].lower() in all_efforts:
        model_part = " ".join(parts[:-1])
        effort = parts[-1].lower()
    else:
        model_part = " ".join(parts)
        effort = None

    if "/" in model_part:
        prefix, remainder = model_part.split("/", 1)
        if prefix.lower() in PROVIDERS:
            return prefix.lower(), remainder, effort

    if model_part.startswith("gemini-"):
        return "openrouter", model_part, effort
    if model_part.startswith(("gpt-", "o1", "o3", "o4")):
        if _provider_ready("openai"):
            return "openai", model_part, effort
        if _provider_ready("openrouter"):
            return "openrouter", model_part, effort
        return "openai", model_part, effort
    if model_part.startswith("deepseek-"):
        if _provider_ready("deepseek"):
            return "deepseek", model_part, effort
        if _provider_ready("openrouter"):
            return "openrouter", model_part, effort
        return "deepseek", model_part, effort
    if "/" in model_part:
        return "openrouter", model_part, effort

    return current_provider, model_part, effort


def apply_model_switch(
    rt: AgentRuntime,
    provider: str,
    model: str | None = None,
    effort: str | None = None,
) -> tuple[bool, str]:
    """Switch the runtime to a new provider/model/effort for this session only.

    The global default (Settings) is deliberately not touched: it seeds new
    sessions, while this session carries its own triple in its meta record.
    """
    from quartz.errors import CredentialError, EndpointConfigError
    from quartz.providers.registry import resolve_context_tokens
    from quartz.providers.selection import build_provider

    old_client = rt.client
    try:
        new_client, pname, new_model, new_effort = build_provider(
            provider=provider,
            model_override=model,
            effort_override=effort,
        )
    except (CredentialError, EndpointConfigError, ValueError) as exc:
        return False, str(exc)
    except Exception as exc:
        return False, f"Failed to switch model: {exc}"

    rt.client = new_client
    rt.provider_name = pname
    rt.model = new_model
    rt.effort = new_effort

    if old_client is not None and old_client is not rt.client:
        _close_old_client(old_client)

    _persist_session_model_config(rt)

    # Resolve from the offline table immediately so model switching never blocks
    # on a /models HTTP round-trip; refresh from the provider in the background.
    try:
        rt.max_context_tokens = resolve_context_tokens(rt.provider_name, rt.model, client=None)
    except Exception:
        logger.debug("Failed to resolve offline context tokens", exc_info=True)

    if callable(getattr(rt.client, "list_model_details", None)) or callable(getattr(rt.client, "list_models", None)):
        target_client = rt.client
        target_provider = rt.provider_name
        target_model = rt.model

        def _refresh_context_tokens() -> None:
            try:
                discovered = resolve_context_tokens(target_provider, target_model, target_client)
                if discovered > 0 and rt.client is target_client and rt.model == target_model:
                    rt.max_context_tokens = discovered
            except Exception:
                logger.debug("Background context token refresh failed", exc_info=True)

        threading.Thread(target=_refresh_context_tokens, daemon=True).start()

    return True, f"Switched to {rt.provider_name} / {rt.model} (effort: {rt.effort})."


def _persist_session_model_config(rt: AgentRuntime) -> None:
    setter = getattr(getattr(rt, "active_session", None), "set_model_config", None)
    if not callable(setter):
        return
    try:
        setter(provider=rt.provider_name, model=rt.model, effort=rt.effort)
    except Exception:
        logger.debug("Failed to persist model config on session", exc_info=True)


def apply_effort_switch(rt: AgentRuntime, effort: str) -> tuple[bool, str]:
    """Set only the reasoning effort for the current session's model.

    Effort is a per-request parameter, so this never rebuilds the provider
    client. The new level is persisted on the session, not the global default.
    """
    from quartz.providers.registry import policy_efforts

    requested = effort.strip().lower()
    if not requested:
        return False, "Usage: /effort <level>"
    levels = policy_efforts(rt.provider_name, rt.model)
    if levels and requested not in levels:
        return False, (
            f"Effort '{requested}' is not supported by {rt.provider_name}/{rt.model}. Supported: {', '.join(levels)}."
        )
    rt.effort = requested
    setter = getattr(getattr(rt, "active_session", None), "set_effort", None)
    if callable(setter):
        try:
            setter(requested)
        except Exception:
            logger.debug("Failed to persist effort on session", exc_info=True)
    return True, f"Effort set to {requested} for {rt.provider_name} / {rt.model} (this session)."


@COMMAND_REGISTRY.register(
    "/effort",
    "Set reasoning effort for the current model (this session)",
    usage="[level]",
    arg_completions=(
        ("low", "Low reasoning effort"),
        ("medium", "Medium reasoning effort"),
        ("high", "High reasoning effort"),
        ("max", "Maximum reasoning effort"),
    ),
)
def _cmd_effort(rt: AgentRuntime, arg: str) -> CommandResult | None:
    trimmed = arg.strip()
    if trimmed:
        ok, msg = apply_effort_switch(rt, trimmed)
        if not ok:
            return CommandResult.error(msg)
        return CommandResult.text(msg, title="/effort")
    from quartz.providers.registry import policy_efforts

    levels = policy_efforts(rt.provider_name, rt.model)
    listing = ", ".join(levels) if levels else "(provider defaults)"
    return CommandResult.text(
        f"Effort for {rt.provider_name} / {rt.model}: {rt.effort}\n"
        f"Supported: {listing}\n"
        f"Usage: /effort <level>  (applies to this session; /settings effort sets the default for new sessions)",
        title="/effort",
    )


@COMMAND_REGISTRY.register(
    "/model",
    "Choose provider, model, and reasoning effort",
    usage="[model] [effort]",
)
def _cmd_model(rt: AgentRuntime, arg: str) -> CommandResult | None:
    trimmed = arg.strip()
    if trimmed:
        provider, model, effort = resolve_model_arg(trimmed, rt.provider_name)
        ok, msg = apply_model_switch(rt, provider, model, effort)
        if not ok:
            return CommandResult.error(f"Failed to switch model: {msg}")
        return CommandResult.text(msg, title="/model")

    return CommandResult.text("Run /model in the terminal to pick provider, model, and reasoning effort.")
