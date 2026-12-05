"""Bot config, AGENTS.md, and long-term session routes."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from quartz.bots import DEFAULT_AGENTS_MD, BotConfig, BotScheduleStore, BotStore
from quartz.web.context import AppContext, bad_request, json_body
from quartz.web.schemas import BotUpdateRequest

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


def create_router(ctx: AppContext) -> APIRouter:
    """Register bot API endpoints."""
    router = APIRouter()

    @router.get("/api/bot")
    async def get_bot() -> dict[str, Any]:
        def _load() -> dict[str, Any]:
            store = BotStore()
            cfg = store.load_config()
            return _bot_state_payload(ctx, store, cfg)

        return await asyncio.to_thread(_load)

    @router.put("/api/bot")
    async def update_bot(request: Request) -> Any:
        body = await json_body(request)
        try:
            parsed = BotUpdateRequest.model_validate(body)
        except Exception as exc:
            return bad_request(str(exc))

        if parsed.name is not None and not parsed.name.strip():
            return bad_request("Bot name cannot be empty.")

        def _save() -> dict[str, Any]:
            store = BotStore()
            cfg = store.load_config()
            if parsed.name is not None:
                cfg.name = parsed.name.strip().lstrip("@") or cfg.name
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

        return await asyncio.to_thread(_save)

    @router.post("/api/bot/reset")
    async def reset_bot_chat() -> dict[str, Any]:
        def _reset() -> dict[str, Any]:
            from quartz.core.session import ORIGIN_WEB, Session

            store = BotStore()
            cfg = store.load_config()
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

        return await asyncio.to_thread(_reset)

    @router.post("/api/bot/reset-agents")
    async def reset_bot_agents() -> dict[str, Any]:
        def _reset_agents() -> dict[str, Any]:
            store = BotStore()
            cfg = store.load_config()
            store.write_agents(DEFAULT_AGENTS_MD)
            return _bot_state_payload(ctx, store, cfg)

        return await asyncio.to_thread(_reset_agents)

    _register_schedule_routes(router)
    return router


def _register_schedule_routes(router: APIRouter) -> None:
    @router.get("/api/bot/schedules")
    async def list_schedules() -> dict[str, Any]:
        items = await asyncio.to_thread(lambda: [s.to_dict() for s in BotScheduleStore().list_schedules()])
        return {"schedules": items}

    @router.post("/api/bot/schedules")
    async def create_schedule(request: Request) -> Any:
        body = await json_body(request)
        name = str(body.get("name") or "").strip()
        schedule_text = str(body.get("scheduleText") or body.get("schedule") or "").strip()
        prompt = str(body.get("prompt") or "").strip()
        enabled = bool(body.get("enabled", True))
        try:
            created = await asyncio.to_thread(
                lambda: BotScheduleStore().create(
                    name=name,
                    schedule_text=schedule_text,
                    prompt=prompt,
                    enabled=enabled,
                )
            )
        except ValueError as exc:
            return bad_request(str(exc))
        return {"schedule": created.to_dict()}

    @router.patch("/api/bot/schedules/{schedule_id}")
    async def update_schedule(schedule_id: str, request: Request) -> Any:
        body = await json_body(request)
        try:
            updated = await asyncio.to_thread(
                lambda: BotScheduleStore().update(
                    schedule_id,
                    name=str(body["name"]) if "name" in body else None,
                    schedule_text=(
                        str(body["scheduleText"])
                        if "scheduleText" in body
                        else (str(body["schedule"]) if "schedule" in body else None)
                    ),
                    prompt=str(body["prompt"]) if "prompt" in body else None,
                    enabled=bool(body["enabled"]) if "enabled" in body else None,
                )
            )
        except KeyError:
            return JSONResponse({"error": f"Schedule {schedule_id} not found"}, status_code=404)
        except ValueError as exc:
            return bad_request(str(exc))
        return {"schedule": updated.to_dict()}

    @router.delete("/api/bot/schedules/{schedule_id}")
    async def delete_schedule(schedule_id: str) -> Any:
        deleted = await asyncio.to_thread(BotScheduleStore().delete, schedule_id)
        if not deleted:
            return JSONResponse({"error": f"Schedule {schedule_id} not found"}, status_code=404)
        return {"deleted": True, "id": schedule_id}

    @router.post("/api/bot/schedules/{schedule_id}/run")
    async def run_schedule_now(schedule_id: str, request: Request) -> Any:
        scheduler = getattr(request.app.state, "bot_scheduler", None)
        if scheduler is None:
            return JSONResponse({"error": "Bot scheduler is unavailable."}, status_code=503)
        try:
            sched = await scheduler.trigger_now(schedule_id)
        except KeyError:
            return JSONResponse({"error": f"Schedule {schedule_id} not found"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return {"triggered": True, "schedule": sched.to_dict()}
