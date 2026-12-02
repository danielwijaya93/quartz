"""FastAPI server factory for `quartz bot` (port 8766)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from quartz.bots import (
    ApprovalBroker,
    BotGroup,
    BotGroupStore,
    BotSecretStore,
    BotSpec,
    BotStore,
    WakeUpEvent,
)
from quartz.bots.group_engine import GroupTurnCoordinator
from quartz.core.turn import TurnStatus
from quartz.web.auth import extract_request_token, verify_token
from quartz.web.bot_executor import ApprovalGateBridge, run_bot_turn, run_bot_wakeup
from quartz.web.bot_runner import BotRunner
from quartz.web.context import AppContext, is_allowed_origin, native_origins
from quartz.web.push import PushStore
from quartz.web.routes import auth, bot_chat, bots, metrics, settings
from quartz.web.session import BuildRuntime, SessionManager
from quartz.web.sidebar import SidebarStore
from quartz.web.turn_coordinator import TurnRunner, run_interactive_turn

_PUBLIC_API_PATHS = frozenset(
    {"/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/logout"}
)


def _has_bot_entry(directory: Path) -> bool:
    return (directory / "bot.html").is_file() or (directory / "index.html").is_file()


def resolve_bot_static_dir(explicit: Path | None = None) -> Path | None:
    """Find the built Bot SPA (`webapp/dist-bot`), or None when not built."""
    if explicit is not None:
        return explicit if _has_bot_entry(explicit) else None
    candidates: list[Path] = []
    env = os.environ.get("QUARTZ_BOT_STATIC")
    if env:
        candidates.append(Path(env).expanduser())
    here = Path(__file__).resolve()
    candidates.append(here.parent / "_bot_static")
    candidates.append(here.parents[3] / "webapp" / "dist-bot")
    for candidate in candidates:
        if _has_bot_entry(candidate):
            return candidate
    return None


def _is_bot_webhook_path(method: str, path: str) -> bool:
    return (
        method == "POST"
        and path.startswith("/api/bots/")
        and path.endswith("/webhook")
        and path.count("/") == 4
    )


def create_bot_app(
    *,
    build: BuildRuntime,
    cwd: Path,
    static_dir: Path | None = None,
    dev: bool = False,
    runner: TurnRunner = run_interactive_turn,
    auth_token: str | None = None,
    bots_dir: Path | None = None,
    enable_bot_runner: bool | None = None,
) -> FastAPI:
    """Build the dedicated FastAPI app for `quartz bot` on port 8766."""
    manager = SessionManager(build, cwd=cwd, runner=runner)
    bot_store = BotStore(bots_dir)
    bot_secret_store = BotSecretStore(bot_store.db)
    approval_broker = ApprovalBroker(bot_store.db)
    bot_group_store = BotGroupStore(bot_store.db)
    approval_bridge = ApprovalGateBridge()
    hub = bot_chat.BotHubBroker()

    push_ref: PushStore | None = None
    push_lock = threading.Lock()

    def push_store() -> PushStore:
        nonlocal push_ref
        with push_lock:
            if push_ref is None:
                push_ref = PushStore()
            return push_ref

    def _unused_sidebar() -> SidebarStore:
        return SidebarStore.load()

    async def _on_approval_requested(req: Any) -> None:
        await hub.broadcast(
            {
                "type": "approval_requested",
                "botId": req.bot_id,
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

    async def _run_bot_wakeup(bot: BotSpec, event: WakeUpEvent) -> tuple[TurnStatus, str]:
        return await run_bot_wakeup(
            bot,
            event,
            manager=manager,
            bot_store=bot_store,
            approval_broker=approval_broker,
            approval_bridge=approval_bridge,
            get_sidebar=None,
            get_push_store=push_store,
        )

    bot_runner = BotRunner(bot_store, run_wakeup=_run_bot_wakeup)

    from quartz.web.telegram_adapter import TelegramAdapterManager

    async def _on_telegram_wakeup(event: WakeUpEvent) -> str | None:
        bot_runner.enqueue_wakeup(event)
        return None

    telegram_manager = TelegramAdapterManager(
        bot_store,
        bot_secret_store,
        approval_broker,
        on_wakeup=_on_telegram_wakeup,
    )

    async def _execute_group_bot_turn(bot: BotSpec, group: BotGroup, prompt: str) -> str:
        _, reply, _ = await run_bot_turn(
            bot,
            prompt,
            channel="group",
            thread_key=f"{group.group_id}:{bot.id}",
            manager=manager,
            bot_store=bot_store,
            approval_broker=approval_broker,
            approval_bridge=approval_bridge,
            get_sidebar=None,
            get_push_store=push_store,
            resume_thread=True,
            on_approval_requested=_on_approval_requested,
        )
        return reply

    group_coordinator = GroupTurnCoordinator(
        bot_store,
        bot_group_store,
        execute_bot_turn=_execute_group_bot_turn,
        on_event=hub.broadcast,
    )

    should_run_bots = (
        enable_bot_runner
        if enable_bot_runner is not None
        else not os.environ.get("PYTEST_CURRENT_TEST")
    )

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        manager.bind_loop(asyncio.get_running_loop())
        manager.start_watcher()
        if should_run_bots:
            bot_runner.start()
            if telegram_manager.has_enabled_bots():
                telegram_manager.start()
        try:
            yield
        finally:
            with contextlib.suppress(Exception):
                await group_coordinator.aclose()
            with contextlib.suppress(Exception):
                await telegram_manager.stop()
            with contextlib.suppress(Exception):
                await bot_runner.stop()
            with contextlib.suppress(Exception):
                await manager.aclose_all()
            with contextlib.suppress(Exception):
                from quartz.storage.db import close_shared_dbs

                await asyncio.to_thread(close_shared_dbs)

    app = FastAPI(
        title="quartz bot",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    normalized_token = (
        auth_token.strip() if isinstance(auth_token, str) and auth_token.strip() else None
    )
    ctx = AppContext(
        manager=manager,
        sidebar=_unused_sidebar,
        push_store=push_store,
        file_registry=manager.file_registry,
        static_dir=static_dir,
        dev=dev,
        auth_token=normalized_token,
        bot_store=bot_store,
        bot_secret_store=bot_secret_store,
        approval_broker=approval_broker,
        bot_runner=bot_runner,
        approval_bridge=approval_bridge,
        bot_group_store=bot_group_store,
        group_coordinator=group_coordinator,
        telegram_manager=telegram_manager,
        bot_hub_broadcast=hub.broadcast,
    )
    app.state.ctx = ctx

    @app.middleware("http")
    async def _security_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.url.path.startswith("/api/"):
            if not is_allowed_origin(
                request.headers.get("origin"),
                request.headers.get("host"),
                dev=dev,
            ):
                return JSONResponse({"error": "Forbidden origin"}, status_code=403)
            if request.method in ("POST", "PUT", "PATCH"):
                content_type = request.headers.get("content-type", "")
                media_type = content_type.split(";", 1)[0].strip().lower()
                if media_type != "application/json":
                    return JSONResponse(
                        {"error": "Content-Type must be application/json"},
                        status_code=415,
                    )
        if (
            ctx.auth_token is not None
            and request.method != "OPTIONS"
            and request.url.path.startswith("/api/")
            and request.url.path not in _PUBLIC_API_PATHS
            and not _is_bot_webhook_path(request.method, request.url.path)
        ):
            candidate = extract_request_token(request)
            if not verify_token(candidate, ctx.auth_token):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
        return await call_next(request)

    app.include_router(auth.create_router(ctx))
    app.include_router(bots.create_router(ctx))
    app.include_router(bot_chat.create_router(ctx, hub))
    app.include_router(settings.create_router(ctx))
    app.include_router(metrics.create_router(ctx))

    allowed = sorted(native_origins())
    app.add_middleware(GZipMiddleware, minimum_size=500)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization"],
        allow_credentials=True,
        max_age=600,
    )

    static = resolve_bot_static_dir(static_dir)
    if static is not None:
        entry = static / ("bot.html" if (static / "bot.html").is_file() else "index.html")

        @app.get("/")
        async def bot_index() -> HTMLResponse:
            return HTMLResponse(entry.read_text(encoding="utf-8"), status_code=200)

        app.mount("/", StaticFiles(directory=str(static), html=True), name="bot_spa")
    else:
        msg = (
            "<h1>quartz bot (dev)</h1><p>Run the bot UI dev server or build <code>webapp/dist-bot</code>.</p>"
            if dev
            else "<h1>quartz bot UI not built</h1><p>Run <code>cd webapp && npm run build:bot</code>.</p>"
        )

        @app.get("/")
        async def index() -> HTMLResponse:
            return HTMLResponse(msg, status_code=200 if dev else 503)

    return app
