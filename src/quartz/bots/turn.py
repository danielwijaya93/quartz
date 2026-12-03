"""Per-turn bot context application and restoration for AgentRuntime."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from typing import Any

from quartz.bots.prompt import build_bot_sandbox_config, format_bot_prompt_section
from quartz.bots.store import BotConfig, BotStore

logger = logging.getLogger(__name__)


def prepare_bot_turn(
    rt: Any,
    store: BotStore,
    config: BotConfig,
) -> Callable[[], None]:
    """Apply bot prompt, sandbox, and optional model/effort overrides for one turn.

    Returns a zero-arg restore callback that reverts the runtime back to its
    previous state once the turn completes.
    """
    orig_system_prompt = rt.system_prompt
    orig_client = rt.client
    orig_provider = rt.provider_name
    orig_model = rt.model
    orig_effort = rt.effort
    orig_max_ctx = rt.max_context_tokens
    orig_sandbox = getattr(rt.kernel, "_sandbox_config", None)

    bot_section = format_bot_prompt_section(store, config)
    rt.system_prompt = f"{orig_system_prompt}\n\n{bot_section}" if orig_system_prompt else bot_section

    if orig_sandbox is not None and hasattr(rt.kernel, "enable_sandbox"):
        rt.kernel.enable_sandbox(build_bot_sandbox_config(orig_sandbox, store, config))

    switched_client: Any = None
    if config.provider or config.model or config.effort:
        try:
            from quartz.providers.registry import resolve_context_tokens
            from quartz.providers.selection import build_provider

            target_provider = config.provider or orig_provider
            new_client, pname, new_model, new_effort = build_provider(
                provider=target_provider,
                model_override=config.model,
                effort_override=config.effort,
            )
            rt.client = new_client
            rt.provider_name = pname
            rt.model = new_model
            rt.effort = new_effort
            switched_client = new_client
            with contextlib.suppress(Exception):
                rt.max_context_tokens = resolve_context_tokens(pname, new_model, new_client)
        except Exception:
            logger.debug("Failed to apply bot model override; keeping session model", exc_info=True)

    def _restore() -> None:
        rt.system_prompt = orig_system_prompt
        rt.client = orig_client
        rt.provider_name = orig_provider
        rt.model = orig_model
        rt.effort = orig_effort
        rt.max_context_tokens = orig_max_ctx
        if orig_sandbox is not None and hasattr(rt.kernel, "enable_sandbox"):
            rt.kernel.enable_sandbox(orig_sandbox)
        if switched_client is not None and switched_client is not orig_client:
            close_fn = getattr(switched_client, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()

    return _restore
