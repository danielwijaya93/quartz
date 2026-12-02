"""1-on-1 bot chat, multi-bot group chat, and `/ws/bot-hub` routes for `quartz bot`."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import Any

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from quartz.bots import BotGroupStore, BotValidationError
from quartz.bots.group_engine import GroupTurnCoordinator
from quartz.web.auth import extract_ws_token, verify_token
from quartz.web.bot_executor import run_bot_turn
from quartz.web.context import AppContext, bad_request, is_allowed_origin, json_body


def _extract_session_messages(rt: Any) -> list[dict[str, Any]]:
    messages = getattr(rt, "messages", None)
    if not isinstance(messages, list):
        return []
    out: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        content = msg.get("content", "")
        text = ""
        tools: list[str] = []
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    t = str(block.get("text", ""))
                    if t:
                        parts.append(t)
                elif btype == "tool_use":
                    tools.append(str(block.get("name", "tool")))
            text = "\n".join(parts)
        if not text.strip() and not tools:
            continue
        out.append(
            {
                "id": f"msg-{idx}",
                "role": role,
                "content": text,
                "tools": tools,
            }
        )
    return out


class BotHubBroker:
    """Tracks connected `/ws/bot-hub` WebSocket clients and broadcasts JSON events."""

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._clients.discard(ws)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        if not self._clients:
            return
        raw = json.dumps(payload)
        stale: list[WebSocket] = []
        for client in list(self._clients):
            try:
                await client.send_text(raw)
            except Exception:
                stale.append(client)
        for client in stale:
            self._clients.discard(client)


def create_router(ctx: AppContext, hub: BotHubBroker) -> APIRouter:
    router = APIRouter()
    dm_tasks: dict[str, asyncio.Task[None]] = {}

    def _group_store() -> BotGroupStore:
        if ctx.bot_group_store is not None:
            return ctx.bot_group_store
        assert ctx.bot_store is not None
        return BotGroupStore(ctx.bot_store.db)

    def _coordinator() -> GroupTurnCoordinator:
        assert ctx.group_coordinator is not None
        return ctx.group_coordinator

    @router.get("/api/bots/{bot_id}/messages")
    async def list_dm_messages(bot_id: str) -> JSONResponse:
        assert ctx.bot_store is not None
        bot = await asyncio.to_thread(ctx.bot_store.get_bot, bot_id)
        if bot is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        sid = await asyncio.to_thread(ctx.bot_store.get_thread_session, bot_id, "quartz_bot", "dm")
        if not sid:
            return JSONResponse({"botId": bot_id, "sessionId": None, "messages": []})
        try:
            ws = await ctx.manager.aget_or_load_session(sid)
        except Exception:
            return JSONResponse({"botId": bot_id, "sessionId": sid, "messages": []})
        return JSONResponse(
            {
                "botId": bot_id,
                "sessionId": sid,
                "messages": _extract_session_messages(ws.runtime),
            }
        )

    @router.post("/api/bots/{bot_id}/messages")
    async def send_dm_message(bot_id: str, request: Request) -> JSONResponse:
        bot_store = ctx.bot_store
        assert bot_store is not None
        bot = await asyncio.to_thread(bot_store.get_bot, bot_id)
        if bot is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        raw = await json_body(request)
        content = str(raw.get("content", "")).strip()
        if not content:
            return bad_request("Message content must not be empty")

        existing_task = dm_tasks.get(bot_id)
        if existing_task is not None and not existing_task.done():
            return JSONResponse({"error": f"Bot {bot_id!r} is already replying"}, status_code=409)

        memory_md = ""
        with contextlib.suppress(KeyError):
            memory_md = await asyncio.to_thread(bot_store.get_memory, bot_id)

        prompt_parts = [
            f"You are {bot.name} (@{bot.id}).",
            f"Goal: {bot.identity.goal}",
        ]
        if bot.identity.responsibility.strip():
            prompt_parts.append(f"Responsibility: {bot.identity.responsibility.strip()}")
        if memory_md.strip():
            prompt_parts.append(f"Memory:\n{memory_md.strip()}")
        prompt_parts.append(f"User message:\n{content}")
        prompt = "\n\n".join(prompt_parts)

        await hub.broadcast(
            {
                "type": "bot_message",
                "botId": bot_id,
                "message": {"id": f"u-{int(time.time() * 1000)}", "role": "user", "content": content, "tools": []},
            }
        )

        async def _run_dm() -> None:
            await hub.broadcast({"type": "bot_typing", "botId": bot_id, "status": "writing"})
            try:
                async def _on_approval(req) -> None:
                    await hub.broadcast(
                        {
                            "type": "approval_requested",
                            "botId": bot_id,
                            "request": {
                                "request_id": req.request_id,
                                "bot_id": req.bot_id,
                                "channel": req.channel,
                                "thread_key": req.thread_key,
                                "action": req.action,
                                "status": req.status,
                                "created_at": req.created_at,
                            },
                        }
                    )

                _, reply, sid = await run_bot_turn(
                    bot,
                    prompt,
                    channel="quartz_bot",
                    thread_key="dm",
                    manager=ctx.manager,
                    bot_store=bot_store,
                    approval_broker=ctx.approval_broker,
                    approval_bridge=ctx.approval_bridge,
                    get_sidebar=None,
                    get_push_store=ctx.push_store,
                    resume_thread=True,
                    on_approval_requested=_on_approval,
                )
                await hub.broadcast(
                    {
                        "type": "bot_message",
                        "botId": bot_id,
                        "sessionId": sid,
                        "message": {
                            "id": f"a-{int(time.time() * 1000)}",
                            "role": "assistant",
                            "content": reply,
                            "tools": [],
                        },
                    }
                )
            except Exception as exc:
                await hub.broadcast(
                    {
                        "type": "bot_message",
                        "botId": bot_id,
                        "message": {
                            "id": f"err-{int(time.time() * 1000)}",
                            "role": "assistant",
                            "content": f"Error: {exc}",
                            "tools": [],
                        },
                    }
                )
            finally:
                await hub.broadcast({"type": "bot_typing", "botId": bot_id, "status": "ready"})

        dm_tasks[bot_id] = asyncio.create_task(_run_dm())
        return JSONResponse({"ok": True, "queued": True}, status_code=202)

    @router.get("/api/groups")
    async def list_groups() -> JSONResponse:
        gs = _group_store()
        groups = await asyncio.to_thread(gs.list_groups)
        return JSONResponse({"groups": [g.to_dict() for g in groups]})

    @router.post("/api/groups")
    async def create_group(request: Request) -> JSONResponse:
        raw = await json_body(request)
        name = str(raw.get("name", "")).strip()
        bot_ids = [str(b) for b in (raw.get("bot_ids") or raw.get("botIds") or [])]
        max_turns = int(raw.get("max_bot_turns", raw.get("maxBotTurns", 4)))
        gs = _group_store()
        try:
            grp = await asyncio.to_thread(gs.create_group, name, bot_ids, max_bot_turns=max_turns)
        except BotValidationError as exc:
            return bad_request(str(exc))
        return JSONResponse({"group": grp.to_dict()}, status_code=201)

    @router.patch("/api/groups/{group_id}")
    async def update_group(group_id: str, request: Request) -> JSONResponse:
        raw = await json_body(request)
        name = str(raw["name"]).strip() if "name" in raw and raw["name"] is not None else None
        raw_bots = raw.get("bot_ids", raw.get("botIds"))
        bot_ids = [str(b) for b in raw_bots] if raw_bots is not None else None
        paused = bool(raw["paused"]) if "paused" in raw and raw["paused"] is not None else None
        raw_max = raw.get("max_bot_turns", raw.get("maxBotTurns"))
        max_turns = int(raw_max) if raw_max is not None else None
        gs = _group_store()
        try:
            grp = await asyncio.to_thread(
                gs.update_group,
                group_id,
                name=name,
                bot_ids=bot_ids,
                paused=paused,
                max_bot_turns=max_turns,
            )
        except BotValidationError as exc:
            return bad_request(str(exc))
        return JSONResponse({"group": grp.to_dict()})

    @router.delete("/api/groups/{group_id}")
    async def delete_group(group_id: str) -> JSONResponse:
        gs = _group_store()
        deleted = await asyncio.to_thread(gs.delete_group, group_id)
        if not deleted:
            return JSONResponse({"error": f"Group {group_id!r} not found"}, status_code=404)
        return JSONResponse({"ok": True, "deleted": group_id})

    @router.get("/api/groups/{group_id}/messages")
    async def list_group_messages(group_id: str) -> JSONResponse:
        gs = _group_store()
        grp = await asyncio.to_thread(gs.get_group, group_id)
        if grp is None:
            return JSONResponse({"error": f"Group {group_id!r} not found"}, status_code=404)
        msgs = await asyncio.to_thread(gs.list_messages, group_id, limit=200)
        return JSONResponse({"group": grp.to_dict(), "messages": [m.to_dict() for m in msgs]})

    @router.post("/api/groups/{group_id}/messages")
    async def send_group_message(group_id: str, request: Request) -> JSONResponse:
        raw = await json_body(request)
        content = str(raw.get("content", "")).strip()
        if not content:
            return bad_request("Message content must not be empty")
        reply_to_id = raw.get("reply_to_id", raw.get("replyToId"))
        reply_int = int(reply_to_id) if reply_to_id is not None else None
        try:
            msg = await _coordinator().handle_user_message(group_id, content, reply_to_id=reply_int)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse({"message": msg.to_dict()}, status_code=202)

    @router.post("/api/groups/{group_id}/pause")
    async def pause_group(group_id: str) -> JSONResponse:
        try:
            grp = await _coordinator().pause_group(group_id)
        except BotValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse({"group": grp.to_dict()})

    @router.post("/api/groups/{group_id}/resume")
    async def resume_group(group_id: str) -> JSONResponse:
        try:
            grp = await _coordinator().resume_group(group_id)
        except BotValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse({"group": grp.to_dict()})

    @router.websocket("/ws/bot-hub")
    async def ws_bot_hub(websocket: WebSocket) -> None:
        if not is_allowed_origin(
            websocket.headers.get("origin"),
            websocket.headers.get("host"),
            dev=ctx.dev,
        ):
            await websocket.close(code=1008)
            return
        if ctx.auth_token is not None:
            candidate = extract_ws_token(websocket)
            if not verify_token(candidate, ctx.auth_token):
                await websocket.close(code=1008)
                return
        await hub.connect(websocket)
        try:
            await websocket.send_text(json.dumps({"type": "hello", "ok": True}))
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            hub.disconnect(websocket)

    return router
