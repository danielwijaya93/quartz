"""Bot management, creator, snapshots, memory, approvals, and webhook routes (`/api/bots*`)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from quartz.bots import (
    BOT_CREATOR_SYSTEM_PROMPT,
    BotValidationError,
    WakeUpEvent,
    draft_bot_from_prompt,
)
from quartz.web.bot_permissions import add_auto_allow_rule
from quartz.web.context import MAX_FRAME_BYTES, AppContext, bad_request, json_body
from quartz.web.routes.bots_helpers import (
    _get_bot_services,
    _merge_patch,
    _normalize_optional_str,
    _serialize_approval,
    _serialize_bot,
    _serialize_run,
    _serialize_snapshot,
    _spec_from_create,
    _verify_github_signature,
)
from quartz.web.schemas import (
    BotApprovalResolveRequest,
    BotCreateRequest,
    BotCreatorDraftRequest,
    BotMemoryUpdateRequest,
    BotPatchRequest,
)
from quartz.web.types import (
    BotApprovalPayload,
    BotSnapshotPayload,
    BotWakeupRunPayload,
    SerializedBotPayload,
)

__all__ = [
    "_merge_patch",
    "_normalize_optional_str",
    "_serialize_bot",
    "_spec_from_create",
    "_verify_github_signature",
    "create_router",
]


def _register_creator_and_approval_routes(router: APIRouter, ctx: AppContext) -> None:
    @router.post("/api/bots/creator/draft")
    async def draft_bot(request: Request) -> JSONResponse:
        raw = await json_body(request)
        try:
            req = BotCreatorDraftRequest.model_validate(raw)
        except ValidationError as exc:
            return bad_request(str(exc))

        store, _, _ = _get_bot_services(ctx)

        def _draft() -> dict[str, object]:
            existing_ids = {b.id for b in store.list_bots()}
            draft = draft_bot_from_prompt(
                req.prompt,
                name=req.name,
                bot_id=req.id,
                default_cwd=req.default_cwd,
                existing_bot_ids=existing_ids,
            )
            payload = draft.to_confirmation_payload()
            payload["systemPrompt"] = BOT_CREATOR_SYSTEM_PROMPT
            return payload

        try:
            payload = await asyncio.to_thread(_draft)
        except BotValidationError as exc:
            msg = str(exc)
            return JSONResponse({"error": msg}, status_code=409 if "already exists" in msg else 400)
        return JSONResponse(payload)

    @router.get("/api/bots/approvals")
    async def list_approvals(bot_id: str | None = None) -> JSONResponse:
        _, _, approvals = _get_bot_services(ctx)

        def _list() -> list[BotApprovalPayload]:
            return [_serialize_approval(req) for req in approvals.list_pending(bot_id=bot_id)]

        try:
            items = await asyncio.to_thread(_list)
        except BotValidationError as exc:
            return bad_request(str(exc))
        return JSONResponse({"approvals": items})

    @router.post("/api/bots/approvals/{request_id}/resolve")
    async def resolve_approval(request_id: str, request: Request) -> JSONResponse:
        raw = await json_body(request)
        try:
            req = BotApprovalResolveRequest.model_validate(raw)
        except ValidationError as exc:
            return bad_request(str(exc))

        store, _, approvals = _get_bot_services(ctx)

        def _resolve() -> tuple[bool, BotApprovalPayload] | None:
            existing = approvals.get_request(request_id)
            if existing is None:
                return None
            won = approvals.resolve(request_id, req.decision, req.actor)
            updated = approvals.get_request(request_id) or existing
            if won and req.decision == "always_allow" and updated.action.strip():
                with contextlib.suppress(KeyError, ValueError):
                    add_auto_allow_rule(store, updated.bot_id, updated.action)
            return won, _serialize_approval(updated)

        result = await asyncio.to_thread(_resolve)
        if result is None:
            return JSONResponse({"error": f"Approval request {request_id!r} not found"}, status_code=404)
        won, serialized = result
        if won and ctx.approval_bridge is not None:
            ctx.approval_bridge.resolve(request_id, req.decision)
        if won and ctx.bot_hub_broadcast is not None:
            maybe = ctx.bot_hub_broadcast({"type": "approval_resolved", "request": serialized})
            if asyncio.iscoroutine(maybe):
                await maybe
        return JSONResponse({"ok": True, "resolved": won, "request": serialized})


def _register_crud_routes(router: APIRouter, ctx: AppContext) -> None:
    @router.get("/api/bots")
    async def list_bots() -> JSONResponse:
        store, secrets, _ = _get_bot_services(ctx)

        def _load() -> list[SerializedBotPayload]:
            return [
                _serialize_bot(bot, secrets.list_secret_names(bot.id))
                for bot in store.list_bots()
            ]

        return JSONResponse({"bots": await asyncio.to_thread(_load)})

    @router.post("/api/bots")
    async def create_bot(request: Request) -> JSONResponse:
        raw = await json_body(request)
        try:
            req = BotCreateRequest.model_validate(raw)
        except ValidationError as exc:
            return bad_request(str(exc))

        spec = _spec_from_create(req)
        store, secrets, _ = _get_bot_services(ctx)

        def _create() -> SerializedBotPayload:
            created = store.create_bot(
                spec,
                memory_md=req.memory_md,
                actor="bot_creator",
                reason="initial creation",
            )
            for name, value in req.secrets.items():
                cleaned_name = name.strip()
                if cleaned_name and value:
                    secrets.set_secret(created.id, cleaned_name, value)
            return _serialize_bot(created, secrets.list_secret_names(created.id))

        try:
            serialized = await asyncio.to_thread(_create)
        except ValueError as exc:
            msg = str(exc)
            return JSONResponse({"error": msg}, status_code=409 if "already exists" in msg else 400)

        if ctx.bot_runner is not None:
            ctx.bot_runner.notify_queue()
        if ctx.telegram_manager is not None:
            with contextlib.suppress(Exception):
                await ctx.telegram_manager.refresh()
        return JSONResponse({"bot": serialized}, status_code=201)

    @router.get("/api/bots/{bot_id}")
    async def get_bot(bot_id: str) -> JSONResponse:
        store, secrets, _ = _get_bot_services(ctx)

        def _get() -> SerializedBotPayload | None:
            bot = store.get_bot(bot_id)
            if bot is None:
                return None
            return _serialize_bot(bot, secrets.list_secret_names(bot.id))

        try:
            serialized = await asyncio.to_thread(_get)
        except BotValidationError as exc:
            return bad_request(str(exc))
        if serialized is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        return JSONResponse({"bot": serialized})

    @router.patch("/api/bots/{bot_id}")
    async def patch_bot(bot_id: str, request: Request) -> JSONResponse:
        store, secrets, _ = _get_bot_services(ctx)
        try:
            existing = await asyncio.to_thread(store.get_bot, bot_id)
        except BotValidationError as exc:
            return bad_request(str(exc))
        if existing is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)

        raw = await json_body(request)
        try:
            req = BotPatchRequest.model_validate(raw)
        except ValidationError as exc:
            return bad_request(str(exc))

        merged = _merge_patch(existing, req)

        def _update() -> SerializedBotPayload:
            reason = (req.reason or "").strip() or "user update"
            updated = store.update_bot(merged, actor="user", reason=reason)
            if req.secrets:
                for name, value in req.secrets.items():
                    cleaned_name = name.strip()
                    if cleaned_name and value:
                        secrets.set_secret(updated.id, cleaned_name, value)
            return _serialize_bot(updated, secrets.list_secret_names(updated.id))

        try:
            serialized = await asyncio.to_thread(_update)
        except ValueError as exc:
            return bad_request(str(exc))
        if ctx.telegram_manager is not None:
            with contextlib.suppress(Exception):
                await ctx.telegram_manager.refresh()
        return JSONResponse({"bot": serialized})

    @router.delete("/api/bots/{bot_id}")
    async def delete_bot(bot_id: str) -> JSONResponse:
        store, _, _ = _get_bot_services(ctx)
        try:
            deleted = await asyncio.to_thread(store.delete_bot, bot_id)
        except BotValidationError as exc:
            return bad_request(str(exc))
        if not deleted:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        if ctx.telegram_manager is not None:
            with contextlib.suppress(Exception):
                await ctx.telegram_manager.refresh()
        return JSONResponse({"ok": True, "deleted": bot_id})


def _register_bot_detail_routes(router: APIRouter, ctx: AppContext) -> None:
    @router.get("/api/bots/{bot_id}/snapshots")
    async def list_snapshots(bot_id: str, limit: int = 20) -> JSONResponse:
        store, _, _ = _get_bot_services(ctx)
        bounded = max(1, min(limit, 100))

        def _load() -> list[BotSnapshotPayload] | None:
            if store.get_bot(bot_id) is None:
                return None
            return [_serialize_snapshot(s) for s in store.list_snapshots(bot_id, limit=bounded)]

        try:
            items = await asyncio.to_thread(_load)
        except BotValidationError as exc:
            return bad_request(str(exc))
        if items is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        return JSONResponse({"botId": bot_id, "snapshots": items})

    @router.post("/api/bots/{bot_id}/rollback/{snapshot_id}")
    async def rollback_snapshot(bot_id: str, snapshot_id: int) -> JSONResponse:
        store, secrets, _ = _get_bot_services(ctx)

        def _rollback() -> SerializedBotPayload:
            restored = store.rollback_snapshot(bot_id, snapshot_id, actor="user")
            return _serialize_bot(restored, secrets.list_secret_names(restored.id))

        try:
            serialized = await asyncio.to_thread(_rollback)
        except BotValidationError as exc:
            return bad_request(str(exc))
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse({"bot": serialized})

    @router.get("/api/bots/{bot_id}/runs")
    async def list_runs(bot_id: str, limit: int = 50) -> JSONResponse:
        store, _, _ = _get_bot_services(ctx)
        bounded = max(1, min(limit, 200))

        def _load() -> list[BotWakeupRunPayload] | None:
            if store.get_bot(bot_id) is None:
                return None
            return [_serialize_run(r) for r in store.list_wakeup_runs(bot_id, limit=bounded)]

        try:
            runs = await asyncio.to_thread(_load)
        except BotValidationError as exc:
            return bad_request(str(exc))
        if runs is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        return JSONResponse({"botId": bot_id, "runs": runs})

    @router.get("/api/bots/{bot_id}/memory")
    async def get_memory(bot_id: str) -> JSONResponse:
        store, _, _ = _get_bot_services(ctx)
        try:
            memory_md = await asyncio.to_thread(store.get_memory, bot_id)
        except BotValidationError as exc:
            return bad_request(str(exc))
        except KeyError:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        return JSONResponse({"botId": bot_id, "memoryMd": memory_md})

    @router.put("/api/bots/{bot_id}/memory")
    async def put_memory(bot_id: str, request: Request) -> JSONResponse:
        raw = await json_body(request)
        try:
            req = BotMemoryUpdateRequest.model_validate(raw)
        except ValidationError as exc:
            return bad_request(str(exc))

        store, _, _ = _get_bot_services(ctx)
        try:
            saved = await asyncio.to_thread(
                store.update_memory,
                bot_id,
                req.memory_md,
                actor="user",
                reason=req.reason,
            )
        except BotValidationError as exc:
            return bad_request(str(exc))
        except KeyError:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)
        return JSONResponse({"botId": bot_id, "memoryMd": saved})

    @router.post("/api/bots/{bot_id}/run")
    async def run_bot_now(bot_id: str) -> JSONResponse:
        store, _, _ = _get_bot_services(ctx)
        try:
            bot = await asyncio.to_thread(store.get_bot, bot_id)
        except BotValidationError as exc:
            return bad_request(str(exc))
        if bot is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)

        event = WakeUpEvent(
            event_id=f"manual:{bot.id}:{uuid.uuid4().hex}",
            bot_id=bot.id,
            source="quartz",
            sender="user",
            thread_key=f"manual:{bot.id}",
            trust_level="owner",
            payload=bot.identity.goal,
            created_at=time.time(),
        )
        enqueued = ctx.bot_runner.enqueue_wakeup(event) if ctx.bot_runner is not None else False
        return JSONResponse({"ok": True, "queued": enqueued, "eventId": event.event_id})

    @router.post("/api/bots/{bot_id}/webhook")
    async def receive_webhook(bot_id: str, request: Request) -> JSONResponse:
        store, secrets, _ = _get_bot_services(ctx)
        try:
            bot = await asyncio.to_thread(store.get_bot, bot_id)
        except BotValidationError as exc:
            return bad_request(str(exc))
        if bot is None:
            return JSONResponse({"error": f"Bot {bot_id!r} not found"}, status_code=404)

        webhook_triggers = [t for t in bot.wakeups.triggers if t.type == "webhook"]
        if not webhook_triggers:
            return bad_request("Bot is not configured for webhooks")

        body_buf = bytearray()
        async for chunk in request.stream():
            body_buf.extend(chunk)
            if len(body_buf) > MAX_FRAME_BYTES:
                return JSONResponse({"error": "Payload too large"}, status_code=413)
        raw_body = bytes(body_buf)

        trigger = webhook_triggers[0]
        secret_name = trigger.secret_name.strip() or "webhook_secret"
        secret_val = await asyncio.to_thread(secrets.get_secret, bot.id, secret_name)
        sig = request.headers.get("x-hub-signature-256")
        if not secret_val or not _verify_github_signature(secret_val, raw_body, sig):
            return JSONResponse({"error": "Invalid webhook signature"}, status_code=401)
        if not bot.enabled:
            return JSONResponse({"ok": True, "queued": False, "reason": "disabled"})

        event_name = request.headers.get("x-github-event", "").strip()
        if trigger.event_filter:
            allowed_events = {e.strip() for e in trigger.event_filter.split(",") if e.strip()}
            if allowed_events and event_name not in allowed_events:
                return JSONResponse({"ok": True, "queued": False, "reason": "filtered"})

        try:
            payload_obj = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return bad_request("Invalid JSON payload")

        delivery = request.headers.get("x-github-delivery", "").strip()
        event_id = (
            f"webhook:{delivery}"
            if delivery
            else f"webhook:{hashlib.sha256(raw_body).hexdigest()[:16]}:{time.time_ns()}"
        )
        event = WakeUpEvent(
            event_id=event_id,
            bot_id=bot.id,
            source="webhook",
            sender=event_name or "webhook",
            thread_key=f"webhook:{trigger.id}",
            trust_level="untrusted",
            payload=json.dumps(payload_obj, sort_keys=True),
            created_at=time.time(),
        )
        enqueued = ctx.bot_runner.enqueue_wakeup(event) if ctx.bot_runner is not None else False
        return JSONResponse({"ok": True, "queued": enqueued, "eventId": event.event_id})


def create_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    _register_creator_and_approval_routes(router, ctx)
    _register_crud_routes(router, ctx)
    _register_bot_detail_routes(router, ctx)
    return router
