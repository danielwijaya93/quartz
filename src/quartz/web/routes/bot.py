"""Bot config, AGENTS.md, and long-term session routes."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from quartz.bots import (
    DEFAULT_AGENTS_MD,
    BotConfig,
    BotRegistry,
    BotScheduleStore,
    BotStore,
)
from quartz.web.context import AppContext, bad_request, json_body
from quartz.web.schemas import BotCreateRequest, BotUpdateRequest

logger = logging.getLogger(__name__)


def _ensure_bot_session_id(ctx: AppContext, store: BotStore, cfg: BotConfig) -> str:
    """Return the bot's long-term session ID, creating a fresh session if needed."""
    from quartz.core.session import ORIGIN_WEB, Session

    if cfg.session_id:
        try:
            existing, _msgs = Session.load(cfg.session_id)
            return existing.id
        except Exception:
            logger.debug("Bot session %s unavailable; creating a new one", cfg.session_id, exc_info=True)
    bot_cwd = store.root
    bot_cwd.mkdir(parents=True, exist_ok=True)
    session = Session.create(bot_cwd, origin=ORIGIN_WEB)
    session.ensure_persisted()
    cfg.session_id = session.id
    store.save_config(cfg)
    ctx.sidebar().rename_if_unset(session.id, cfg.name)
    return session.id


def _available_tools(cwd: Path) -> dict[str, list[str]]:
    from quartz.kernel.helpers import discover_skills
    from quartz.mcp.client import load_mcp_servers

    mcps = sorted(load_mcp_servers(cwd).keys())
    skills = sorted(name for name, _desc, _path in discover_skills())
    return {"mcps": mcps, "skills": skills}


def _bot_state_payload(ctx: AppContext, store: BotStore, cfg: BotConfig) -> dict[str, Any]:
    session_id = _ensure_bot_session_id(ctx, store, cfg)
    tools = _available_tools(ctx.cwd)
    return {
        "config": {
            "id": store.bot_id,
            "name": cfg.name,
            "provider": cfg.provider,
            "model": cfg.model,
            "effort": cfg.effort,
            "richUi": cfg.rich_ui,
            "pushNotifications": cfg.push_notifications,
            "allowedMcps": cfg.allowed_mcps,
            "allowedSkills": cfg.allowed_skills,
            "sessionId": session_id,
        },
        "agentsMd": store.read_agents(),
        "availableMcps": tools["mcps"],
        "availableSkills": tools["skills"],
        "botDir": str(store.root),
        "schedules": [s.to_dict() for s in BotScheduleStore(store.root).list_schedules()],
    }


def _apply_bot_updates(
    ctx: AppContext,
    registry: BotRegistry,
    store: BotStore,
    cfg: BotConfig,
    parsed: BotUpdateRequest,
) -> dict[str, Any]:
    if parsed.name is not None:
        cfg.name = registry.validate_unique_name(parsed.name, exclude_bot_id=store.bot_id)
    if "provider" in parsed.model_fields_set:
        cfg.provider = parsed.provider.strip() if parsed.provider and parsed.provider.strip() else None
    if "model" in parsed.model_fields_set:
        cfg.model = parsed.model.strip() if parsed.model and parsed.model.strip() else None
    if "effort" in parsed.model_fields_set:
        cfg.effort = parsed.effort.strip() if parsed.effort and parsed.effort.strip() else None
    if parsed.rich_ui is not None:
        cfg.rich_ui = parsed.rich_ui
    if parsed.push_notifications is not None:
        cfg.push_notifications = parsed.push_notifications
    if "allowed_mcps" in parsed.model_fields_set:
        cfg.allowed_mcps = parsed.allowed_mcps
    if "allowed_skills" in parsed.model_fields_set:
        cfg.allowed_skills = parsed.allowed_skills
    cfg = store.save_config(cfg)
    if cfg.session_id:
        ctx.sidebar().rename(cfg.session_id, cfg.name)
    if parsed.agents_md is not None:
        store.write_agents(parsed.agents_md)
    return _bot_state_payload(ctx, store, cfg)


def _reset_bot_chat_sync(ctx: AppContext, store: BotStore, cfg: BotConfig) -> dict[str, Any]:
    from quartz.core.session import ORIGIN_WEB, Session

    old_sid = cfg.session_id
    if old_sid:
        ctx.sidebar().hide(old_sid)
    bot_cwd = store.root
    bot_cwd.mkdir(parents=True, exist_ok=True)
    new_sess = Session.create(bot_cwd, origin=ORIGIN_WEB)
    new_sess.ensure_persisted()
    cfg.session_id = new_sess.id
    cfg = store.save_config(cfg)
    ctx.sidebar().rename(new_sess.id, cfg.name)
    return _bot_state_payload(ctx, store, cfg)


def create_router(ctx: AppContext) -> APIRouter:
    """Register bot API endpoints."""
    router = APIRouter()

    @router.get("/api/bots")
    async def list_bots() -> dict[str, Any]:
        def _load() -> dict[str, Any]:
            reg = BotRegistry()
            return {"bots": [_bot_state_payload(ctx, store, cfg) for store, cfg in reg.list_bots()]}

        return await asyncio.to_thread(_load)

    @router.post("/api/bots")
    async def create_bot(request: Request) -> Any:
        body = await json_body(request)
        try:
            parsed = BotCreateRequest.model_validate(body)
        except Exception as exc:
            return bad_request(str(exc))

        def _create() -> dict[str, Any]:
            reg = BotRegistry()
            store, cfg = reg.create_bot(
                name=parsed.name,
                provider=parsed.provider,
                model=parsed.model,
                effort=parsed.effort,
                rich_ui=parsed.rich_ui,
                push_notifications=parsed.push_notifications,
                allowed_mcps=parsed.allowed_mcps,
                allowed_skills=parsed.allowed_skills,
                agents_md=parsed.agents_md,
            )
            return _bot_state_payload(ctx, store, cfg)

        try:
            payload = await asyncio.to_thread(_create)
        except ValueError as exc:
            msg = str(exc)
            status = 409 if "already exists" in msg else 400
            return JSONResponse({"error": msg}, status_code=status)
        return JSONResponse(payload, status_code=201)

    @router.get("/api/bots/{bot_id}")
    async def get_bot_by_id(bot_id: str) -> Any:
        def _load() -> dict[str, Any] | None:
            found = BotRegistry().get_bot(bot_id)
            if found is None:
                return None
            return _bot_state_payload(ctx, *found)

        payload = await asyncio.to_thread(_load)
        if payload is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        return payload

    @router.put("/api/bots/{bot_id}")
    async def update_bot_by_id(bot_id: str, request: Request) -> Any:
        body = await json_body(request)
        try:
            parsed = BotUpdateRequest.model_validate(body)
        except Exception as exc:
            return bad_request(str(exc))

        if parsed.name is not None and not parsed.name.strip().lstrip("@"):
            return bad_request("Bot name cannot be empty.")

        def _save() -> dict[str, Any] | None:
            reg = BotRegistry()
            found = reg.get_bot(bot_id)
            if found is None:
                return None
            store, cfg = found
            return _apply_bot_updates(ctx, reg, store, cfg, parsed)

        try:
            payload = await asyncio.to_thread(_save)
        except ValueError as exc:
            msg = str(exc)
            status = 409 if "already exists" in msg else 400
            return JSONResponse({"error": msg}, status_code=status)
        if payload is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        return payload

    @router.delete("/api/bots/{bot_id}")
    async def delete_bot_by_id(bot_id: str) -> Any:
        deleted = await asyncio.to_thread(BotRegistry().delete_bot, bot_id)
        if not deleted:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        return {"ok": True, "deletedId": bot_id}

    @router.post("/api/bots/{bot_id}/reset")
    async def reset_bot_chat_by_id(bot_id: str) -> Any:
        def _reset() -> dict[str, Any] | None:
            found = BotRegistry().get_bot(bot_id)
            if found is None:
                return None
            return _reset_bot_chat_sync(ctx, *found)

        payload = await asyncio.to_thread(_reset)
        if payload is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        return payload

    @router.post("/api/bots/{bot_id}/reset-agents")
    async def reset_bot_agents_by_id(bot_id: str) -> Any:
        def _reset_agents() -> dict[str, Any] | None:
            found = BotRegistry().get_bot(bot_id)
            if found is None:
                return None
            store, cfg = found
            store.write_agents(DEFAULT_AGENTS_MD)
            return _bot_state_payload(ctx, store, cfg)

        payload = await asyncio.to_thread(_reset_agents)
        if payload is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        return payload

    # Legacy single-bot aliases (/api/bot*) targeting the default/first bot.
    @router.get("/api/bot")
    async def get_bot() -> Any:
        def _load() -> dict[str, Any] | None:
            found = BotRegistry().get_default_or_first()
            if found is None:
                return None
            return _bot_state_payload(ctx, *found)

        payload = await asyncio.to_thread(_load)
        if payload is None:
            return JSONResponse({"error": "No bots configured"}, status_code=404)
        return payload

    @router.put("/api/bot")
    async def update_bot(request: Request) -> Any:
        body = await json_body(request)
        try:
            parsed = BotUpdateRequest.model_validate(body)
        except Exception as exc:
            return bad_request(str(exc))

        if parsed.name is not None and not parsed.name.strip().lstrip("@"):
            return bad_request("Bot name cannot be empty.")

        def _save() -> dict[str, Any] | None:
            reg = BotRegistry()
            found = reg.get_default_or_first()
            if found is None:
                return None
            store, cfg = found
            return _apply_bot_updates(ctx, reg, store, cfg, parsed)

        try:
            payload = await asyncio.to_thread(_save)
        except ValueError as exc:
            msg = str(exc)
            status = 409 if "already exists" in msg else 400
            return JSONResponse({"error": msg}, status_code=status)
        if payload is None:
            return JSONResponse({"error": "No bots configured"}, status_code=404)
        return payload

    @router.post("/api/bot/reset")
    async def reset_bot_chat() -> Any:
        def _reset() -> dict[str, Any] | None:
            found = BotRegistry().get_default_or_first()
            if found is None:
                return None
            return _reset_bot_chat_sync(ctx, *found)

        payload = await asyncio.to_thread(_reset)
        if payload is None:
            return JSONResponse({"error": "No bots configured"}, status_code=404)
        return payload

    @router.post("/api/bot/reset-agents")
    async def reset_bot_agents() -> Any:
        def _reset_agents() -> dict[str, Any] | None:
            found = BotRegistry().get_default_or_first()
            if found is None:
                return None
            store, cfg = found
            store.write_agents(DEFAULT_AGENTS_MD)
            return _bot_state_payload(ctx, store, cfg)

        payload = await asyncio.to_thread(_reset_agents)
        if payload is None:
            return JSONResponse({"error": "No bots configured"}, status_code=404)
        return payload

    _register_schedule_routes(router)
    return router


def _resolve_schedule_store(bot_id: str | None) -> BotScheduleStore | None:
    reg = BotRegistry()
    found = reg.get_bot(bot_id) if bot_id is not None else reg.get_default_or_first()
    if found is None:
        return None
    store, _ = found
    return BotScheduleStore(store.root)


def _register_schedule_routes(router: APIRouter) -> None:
    async def _list_impl(bot_id: str | None) -> Any:
        def _load() -> list[dict[str, Any]] | None:
            sched_store = _resolve_schedule_store(bot_id)
            if sched_store is None:
                return None
            return [s.to_dict() for s in sched_store.list_schedules()]

        items = await asyncio.to_thread(_load)
        if items is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        return {"schedules": items}

    async def _create_impl(bot_id: str | None, request: Request) -> Any:
        body = await json_body(request)
        name = str(body.get("name") or "").strip()
        schedule_text = str(body.get("scheduleText") or body.get("schedule") or "").strip()
        prompt = str(body.get("prompt") or "").strip()
        script = str(body.get("script") or "").strip()
        enabled = bool(body.get("enabled", True))

        def _create() -> dict[str, Any] | None:
            sched_store = _resolve_schedule_store(bot_id)
            if sched_store is None:
                return None
            return sched_store.create(
                name=name,
                schedule_text=schedule_text,
                prompt=prompt,
                script=script,
                enabled=enabled,
            ).to_dict()

        try:
            created = await asyncio.to_thread(_create)
        except ValueError as exc:
            return bad_request(str(exc))
        if created is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        return {"schedule": created}

    async def _update_impl(bot_id: str | None, schedule_id: str, request: Request) -> Any:
        body = await json_body(request)

        def _update() -> dict[str, Any] | None:
            sched_store = _resolve_schedule_store(bot_id)
            if sched_store is None:
                return None
            return sched_store.update(
                schedule_id,
                name=str(body["name"]) if "name" in body else None,
                schedule_text=(
                    str(body["scheduleText"])
                    if "scheduleText" in body
                    else (str(body["schedule"]) if "schedule" in body else None)
                ),
                prompt=str(body["prompt"]) if "prompt" in body else None,
                script=str(body["script"]) if "script" in body else None,
                enabled=bool(body["enabled"]) if "enabled" in body else None,
            ).to_dict()

        try:
            updated = await asyncio.to_thread(_update)
        except KeyError:
            return JSONResponse({"error": f"Schedule {schedule_id} not found"}, status_code=404)
        except ValueError as exc:
            return bad_request(str(exc))
        if updated is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        return {"schedule": updated}

    async def _delete_impl(bot_id: str | None, schedule_id: str) -> Any:
        def _del() -> bool | None:
            sched_store = _resolve_schedule_store(bot_id)
            if sched_store is None:
                return None
            return sched_store.delete(schedule_id)

        deleted = await asyncio.to_thread(_del)
        if deleted is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        if not deleted:
            return JSONResponse({"error": f"Schedule {schedule_id} not found"}, status_code=404)
        return {"deleted": True, "id": schedule_id}

    async def _run_impl(bot_id: str | None, schedule_id: str, request: Request) -> Any:
        scheduler = getattr(request.app.state, "bot_scheduler", None)
        if scheduler is None:
            return JSONResponse({"error": "Bot scheduler is unavailable."}, status_code=503)
        try:
            sched = await scheduler.trigger_now(schedule_id, bot_id=bot_id)
        except KeyError:
            return JSONResponse({"error": f"Schedule {schedule_id} not found"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return {"triggered": True, "schedule": sched.to_dict()}

    @router.get("/api/bots/{bot_id}/schedules")
    async def list_bot_schedules(bot_id: str) -> Any:
        return await _list_impl(bot_id)

    @router.post("/api/bots/{bot_id}/schedules")
    async def create_bot_schedule(bot_id: str, request: Request) -> Any:
        return await _create_impl(bot_id, request)

    @router.patch("/api/bots/{bot_id}/schedules/{schedule_id}")
    async def update_bot_schedule(bot_id: str, schedule_id: str, request: Request) -> Any:
        return await _update_impl(bot_id, schedule_id, request)

    @router.delete("/api/bots/{bot_id}/schedules/{schedule_id}")
    async def delete_bot_schedule(bot_id: str, schedule_id: str) -> Any:
        return await _delete_impl(bot_id, schedule_id)

    @router.post("/api/bots/{bot_id}/schedules/{schedule_id}/run")
    async def run_bot_schedule_now(bot_id: str, schedule_id: str, request: Request) -> Any:
        return await _run_impl(bot_id, schedule_id, request)

    @router.get("/api/bot/schedules")
    async def list_schedules() -> Any:
        return await _list_impl(None)

    @router.post("/api/bot/schedules")
    async def create_schedule(request: Request) -> Any:
        return await _create_impl(None, request)

    @router.patch("/api/bot/schedules/{schedule_id}")
    async def update_schedule(schedule_id: str, request: Request) -> Any:
        return await _update_impl(None, schedule_id, request)

    @router.delete("/api/bot/schedules/{schedule_id}")
    async def delete_schedule(schedule_id: str) -> Any:
        return await _delete_impl(None, schedule_id)

    @router.post("/api/bot/schedules/{schedule_id}/run")
    async def run_schedule_now(schedule_id: str, request: Request) -> Any:
        return await _run_impl(None, schedule_id, request)
