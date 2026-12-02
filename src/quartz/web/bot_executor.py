"""Async bot wake-up executor for Quartz Bots v2."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quartz.bots import (
    ApprovalBroker,
    ApprovalDecision,
    ApprovalRequest,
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

__all__ = [
    "ApprovalGateBridge",
    "build_bot_wakeup_prompt",
    "run_bot_turn",
    "run_bot_wakeup",
]


class ApprovalGateBridge:
    """Maps SQLite ApprovalRequest IDs to live parked WebSession permission gates."""

    def __init__(self) -> None:
        self._pending: dict[str, tuple[Any, str]] = {}

    def register(self, approval_id: str, ws: Any, perm_request_id: str) -> None:
        self._pending[approval_id] = (ws, perm_request_id)

    def resolve(self, approval_id: str, decision: ApprovalDecision) -> bool:
        entry = self._pending.pop(approval_id, None)
        if entry is None:
            return False
        ws, perm_request_id = entry
        gate_decision = "allow_once" if decision in ("allow_once", "always_allow") else "reject"
        resolve_fn = getattr(ws, "resolve_permission", None)
        if callable(resolve_fn):
            resolve_fn(perm_request_id, gate_decision)
            return True
        return False

    def clear_session(self, ws: Any) -> None:
        stale = [k for k, (sess, _) in self._pending.items() if sess is ws]
        for k in stale:
            self._pending.pop(k, None)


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
    channel: str,
    thread_key: str,
    bot_store: BotStore,
    sidebar: SidebarStore | None,
) -> None:
    rt.active_session.set_origin(ORIGIN_BOT)
    if sidebar is not None:
        sidebar.rename(rt.active_session.id, f"[Bot] {bot.name}")
    bot_store.set_thread_session(bot.id, channel, thread_key, rt.active_session.id)


def _record_parked_approval(
    ws: Any,
    rt: Any,
    bot: BotSpec,
    channel: str,
    thread_key: str,
    approval_broker: ApprovalBroker | None,
    get_push_store: Callable[[], PushStore | None] | None,
) -> tuple[str, str, ApprovalRequest | None]:
    pending = getattr(ws, "_pending_permission", None) or {}
    command = str(pending.get("command", ""))
    perm_id = str(pending.get("request_id", ""))
    created_req: ApprovalRequest | None = None
    if approval_broker is not None:
        created_req = approval_broker.create_request(
            bot_id=bot.id,
            channel=channel,
            thread_key=thread_key,
            action=command or "permission_required",
        )
    if get_push_store is not None:
        from quartz.settings import load_settings

        notif_settings = load_settings()
        if notif_settings.notifications and notif_settings.notify_approval:
            ps = get_push_store()
            if ps is not None:
                notify_bot_parked(ps, bot, rt.active_session.id, command)
    return command, perm_id, created_req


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


async def _open_or_resume_bot_session(
    manager: SessionManager,
    bot_store: BotStore,
    bot: BotSpec,
    channel: str,
    thread_key: str,
    target_cwd: Path | None,
    *,
    resume_thread: bool,
) -> Any:
    if resume_thread:
        existing_sid = await asyncio.to_thread(bot_store.get_thread_session, bot.id, channel, thread_key)
        if existing_sid:
            with contextlib.suppress(Exception):
                return await manager.aget_or_load_session(existing_sid)
    return await manager.acreate_session(cwd=target_cwd)


async def run_bot_turn(
    bot: BotSpec,
    prompt: str,
    *,
    channel: str,
    thread_key: str,
    manager: SessionManager,
    bot_store: BotStore,
    approval_broker: ApprovalBroker | None = None,
    approval_bridge: ApprovalGateBridge | None = None,
    get_sidebar: Callable[[], SidebarStore] | None = None,
    get_push_store: Callable[[], PushStore | None] | None = None,
    resume_thread: bool = True,
    on_approval_requested: Callable[[ApprovalRequest], Any] | None = None,
) -> tuple[TurnStatus, str, str]:
    """Execute one bot turn (1-on-1, group, or wake-up) and return (status, full_text, session_id)."""
    scope = KernelScope.from_bot_spec(bot)
    target_cwd = Path(scope.allowed_paths[0]) if scope.allowed_paths else None
    ws = await _open_or_resume_bot_session(
        manager,
        bot_store,
        bot,
        channel,
        thread_key,
        target_cwd,
        resume_thread=resume_thread,
    )
    set_scope = getattr(ws, "set_bot_scope", None)
    if callable(set_scope):
        set_scope(scope)
    ws.set_auto_allow_check(
        lambda req: evaluate_bot_command(bot.permissions, getattr(req, "command_display", ""))
        == "allow"
    )
    rt = ws.runtime
    if scope.provider or scope.model or scope.effort:
        await asyncio.to_thread(_apply_bot_model_override, rt, scope)

    sidebar = get_sidebar() if get_sidebar is not None else None
    await asyncio.to_thread(_record_bot_session_metadata, rt, bot, channel, thread_key, bot_store, sidebar)

    await ws.start_turn_async(prompt, [])
    seen_perm_ids: set[str] = set()
    try:
        while ws.turn_running or ws.has_pending_permission:
            if ws.has_pending_permission:
                pending = getattr(ws, "_pending_permission", None) or {}
                perm_id = str(pending.get("request_id", ""))
                if perm_id not in seen_perm_ids:
                    seen_perm_ids.add(perm_id)
                    cmd, _, created_req = await asyncio.to_thread(
                        _record_parked_approval,
                        ws,
                        rt,
                        bot,
                        channel,
                        thread_key,
                        approval_broker,
                        get_push_store,
                    )
                    if approval_bridge is None:
                        return (
                            TurnStatus.WAITING_PERMISSION,
                            f"waiting approval: {cmd}" if cmd else "waiting approval",
                            rt.active_session.id,
                        )
                    if created_req is not None:
                        approval_bridge.register(created_req.request_id, ws, perm_id)
                        if on_approval_requested is not None:
                            maybe = on_approval_requested(created_req)
                            if asyncio.iscoroutine(maybe):
                                await maybe
            await asyncio.sleep(0.2)
    finally:
        if approval_bridge is not None:
            approval_bridge.clear_session(ws)

    output = _extract_last_assistant_text(rt)
    return TurnStatus.OK, output.strip(), rt.active_session.id


async def run_bot_wakeup(
    bot: BotSpec,
    event: WakeUpEvent,
    *,
    manager: SessionManager,
    bot_store: BotStore,
    approval_broker: ApprovalBroker | None = None,
    approval_bridge: ApprovalGateBridge | None = None,
    get_sidebar: Callable[[], SidebarStore] | None = None,
    get_push_store: Callable[[], PushStore | None] | None = None,
) -> tuple[TurnStatus, str]:
    """Spawn a scoped session off the event loop and execute one bot wake-up event."""
    memory_md = ""
    with contextlib.suppress(KeyError):
        memory_md = await asyncio.to_thread(bot_store.get_memory, bot.id)

    prompt = build_bot_wakeup_prompt(bot, event, memory_md=memory_md)
    status, output, _ = await run_bot_turn(
        bot,
        prompt,
        channel=event.source,
        thread_key=event.thread_key,
        manager=manager,
        bot_store=bot_store,
        approval_broker=approval_broker,
        approval_bridge=approval_bridge,
        get_sidebar=get_sidebar,
        get_push_store=get_push_store,
        resume_thread=False,
    )
    if status == TurnStatus.WAITING_PERMISSION:
        return status, output
    if bot.wakeups.quiet_runs and is_quiet_noop(output):
        return TurnStatus.OK, "NO_OP"
    return TurnStatus.OK, output[:240]
