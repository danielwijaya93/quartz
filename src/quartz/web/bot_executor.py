"""Async bot wake-up executor for Quartz Bots v2."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quartz.bots import (
    ApprovalBroker,
    BotSpec,
    BotStore,
    KernelScope,
    WakeUpEvent,
    is_quiet_noop,
    wrap_untrusted_payload,
)
from quartz.core.session import ORIGIN_BOT
from quartz.core.turn import TurnStatus
from quartz.web.bot_permissions import evaluate_bot_command, notify_bot_parked
from quartz.web.push import PushStore
from quartz.web.session import SessionManager
from quartz.web.sidebar import SidebarStore

__all__ = ["build_bot_wakeup_prompt", "run_bot_wakeup"]


def _apply_bot_model_override(rt: Any, scope: KernelScope) -> None:
    from quartz.providers.registry import resolve_context_tokens
    from quartz.providers.selection import build_provider

    old_client = rt.client
    new_client, pname, new_model, new_effort = build_provider(
        provider=scope.provider or "auto",
        model_override=scope.model,
        effort_override=scope.effort,
    )
    rt.client = new_client
    rt.provider_name = pname
    rt.model = new_model
    rt.effort = new_effort
    if old_client is not None and old_client is not rt.client:
        close_fn = getattr(old_client, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                close_fn()
    with contextlib.suppress(Exception):
        rt.max_context_tokens = resolve_context_tokens(pname, new_model, new_client)


def _record_bot_session_metadata(
    rt: Any,
    bot: BotSpec,
    event: WakeUpEvent,
    bot_store: BotStore,
    sidebar: SidebarStore,
) -> None:
    rt.active_session.set_origin(ORIGIN_BOT)
    sidebar.rename(rt.active_session.id, f"[Bot] {bot.name}")
    bot_store.set_thread_session(bot.id, event.source, event.thread_key, rt.active_session.id)


def _record_parked_approval(
    ws: Any,
    rt: Any,
    bot: BotSpec,
    event: WakeUpEvent,
    approval_broker: ApprovalBroker | None,
    get_push_store: Callable[[], PushStore | None] | None,
) -> str:
    pending = getattr(ws, "_pending_permission", None) or {}
    command = str(pending.get("command", ""))
    if approval_broker is not None:
        approval_broker.create_request(
            bot_id=bot.id,
            channel=event.source,
            thread_key=event.thread_key,
            action=command or "permission_required",
        )
    if get_push_store is not None:
        from quartz.settings import load_settings

        notif_settings = load_settings()
        if notif_settings.notifications and notif_settings.notify_approval:
            ps = get_push_store()
            if ps is not None:
                notify_bot_parked(ps, bot, rt.active_session.id, command)
    return command


def build_bot_wakeup_prompt(bot: BotSpec, event: WakeUpEvent, *, memory_md: str = "") -> str:
    """Build a scoped wake-up prompt separating owner instructions from untrusted payloads."""
    parts = [
        f"[Bot: {bot.name} ({bot.id})] Wake-up via {event.source} (sender: {event.sender})",
        f"Goal: {bot.identity.goal}",
    ]
    if bot.identity.responsibility.strip():
        parts.append(f"Responsibility: {bot.identity.responsibility.strip()}")
    if memory_md.strip():
        parts.append(f"Memory:\n{memory_md.strip()}")
    if bot.wakeups.quiet_runs and event.source in ("cron", "poll"):
        parts.append(
            "Quiet-run rule: If nothing requires attention or notification, respond with exactly `NO_OP`."
        )
    wrapped = wrap_untrusted_payload(event)
    if wrapped.strip():
        parts.append(f"Wake-up payload:\n{wrapped}")
    return "\n\n".join(parts)


def _extract_last_assistant_text(rt: Any) -> str:
    messages = getattr(rt, "messages", None)
    if not isinstance(messages, list):
        return ""
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            content = msg.get("content", "")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                texts = [
                    str(block.get("text", ""))
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                ]
                return "\n".join(t for t in texts if t)
    return ""


async def run_bot_wakeup(
    bot: BotSpec,
    event: WakeUpEvent,
    *,
    manager: SessionManager,
    bot_store: BotStore,
    approval_broker: ApprovalBroker | None = None,
    get_sidebar: Callable[[], SidebarStore],
    get_push_store: Callable[[], PushStore | None] | None = None,
) -> tuple[TurnStatus, str]:
    """Spawn a scoped session off the event loop and execute one bot wake-up event."""
    scope = KernelScope.from_bot_spec(bot)
    target_cwd = Path(scope.allowed_paths[0]) if scope.allowed_paths else None
    ws = await manager.acreate_session(cwd=target_cwd)
    ws.set_auto_allow_check(
        lambda req: evaluate_bot_command(bot.permissions, getattr(req, "command_display", ""))
        == "allow"
    )
    rt = ws.runtime
    if scope.provider or scope.model or scope.effort:
        await asyncio.to_thread(_apply_bot_model_override, rt, scope)

    await asyncio.to_thread(_record_bot_session_metadata, rt, bot, event, bot_store, get_sidebar())

    memory_md = ""
    with contextlib.suppress(KeyError):
        memory_md = await asyncio.to_thread(bot_store.get_memory, bot.id)

    prompt = build_bot_wakeup_prompt(bot, event, memory_md=memory_md)
    await ws.start_turn_async(prompt, [])
    while ws.turn_running:
        if ws.has_pending_permission:
            cmd = await asyncio.to_thread(
                _record_parked_approval, ws, rt, bot, event, approval_broker, get_push_store
            )
            return TurnStatus.WAITING_PERMISSION, f"waiting approval: {cmd}" if cmd else "waiting approval"
        await asyncio.sleep(0.2)
    if ws.has_pending_permission:
        cmd = await asyncio.to_thread(
            _record_parked_approval, ws, rt, bot, event, approval_broker, get_push_store
        )
        return TurnStatus.WAITING_PERMISSION, f"waiting approval: {cmd}" if cmd else "waiting approval"

    output = _extract_last_assistant_text(rt)
    if bot.wakeups.quiet_runs and is_quiet_noop(output):
        return TurnStatus.OK, "NO_OP"
    return TurnStatus.OK, output.strip()[:240]
