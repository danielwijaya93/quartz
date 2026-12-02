"""The `quartz web` HTTP + WebSocket app."""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from quartz.bots import ApprovalBroker, BotSecretStore, BotSpec, BotStore, WakeUpEvent
from quartz.core.turn import TurnStatus, run_interactive_turn
from quartz.web.auth import extract_request_token, verify_token
from quartz.web.bot_executor import run_bot_wakeup
from quartz.web.bot_runner import BotRunner
from quartz.web.context import (
    MAX_FRAME_BYTES,
    AppContext,
    native_origins,
)
from quartz.web.context import (
    is_allowed_origin as _is_allowed_origin,
)
from quartz.web.push import PushStore, format_push_payload, should_send_push
from quartz.web.routes import auth, bots, files, metrics, push, sessions, settings, ws
from quartz.web.session import BuildRuntime, SessionManager, TurnRunner, WebSession
from quartz.web.sidebar import SidebarStore

__all__ = ["MAX_FRAME_BYTES", "_is_allowed_origin", "create_app", "native_origins", "resolve_static_dir"]

_MISSING_BUILD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Quartz web</title>
<style>
 body{{background:#0b0c0e;color:#e6e7ea;font:14px/1.6 ui-monospace,SFMono-Regular,Menlo,monospace;
      max-width:56rem;margin:12vh auto;padding:0 1.5rem}}
 h1{{font-size:1.1rem;letter-spacing:.04em;text-transform:uppercase;color:#9aa0a6}}
 code{{background:#171a1e;border:1px solid #262b31;padding:.15rem .35rem;border-radius:3px}}
 pre{{background:#171a1e;border:1px solid #262b31;padding:.9rem 1rem;overflow:auto}}
 a{{color:#7cc4ff}}
</style></head><body>
<h1>Quartz web — client not built</h1>
<p>The server is running, but there is no built client at <code>{where}</code>.</p>
<pre>cd webapp
npm ci
npm run build</pre>
<p>Then reload this page. For live editing, run <code>npm run dev</code> in
<code>webapp/</code> instead and use the Vite URL it prints.</p>
</body></html>
"""

_MISSING_DEV = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Quartz web — dev</title>
<style>
 body{{background:#0b0c0e;color:#e6e7ea;font:14px/1.6 ui-monospace,SFMono-Regular,Menlo,monospace;
      max-width:56rem;margin:12vh auto;padding:0 1.5rem}}
 h1{{font-size:1.1rem;letter-spacing:.04em;text-transform:uppercase;color:#9aa0a6}}
 code{{background:#171a1e;border:1px solid #262b31;padding:.15rem .35rem;border-radius:3px}}
</style></head><body>
<h1>Quartz web — dev mode</h1>
<p>This server is API-only in dev mode. Run the client separately and point it at this
server:</p>
<pre>cd webapp &amp;&amp; npm run dev</pre>
<p>The Vite dev server proxies <code>/ws</code> here, so open the URL it prints.</p>
</body></html>
"""


def resolve_static_dir(explicit: Path | None = None) -> Path | None:
    """Find the built SPA, or ``None`` when nothing has been built yet."""
    if explicit is not None:
        return explicit if (explicit / "index.html").is_file() else None

    candidates: list[Path] = []
    env = os.environ.get("QUARTZ_WEB_STATIC")
    if env:
        candidates.append(Path(env).expanduser())
    here = Path(__file__).resolve()
    candidates.append(here.parent / "_static")
    candidates.append(here.parents[3] / "webapp" / "dist")
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate
    return None


_PUBLIC_API_PATHS = frozenset(
    {"/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/logout"}
)


def _is_bot_webhook_path(method: str, path: str) -> bool:
    return (
        method == "POST"
        and path.startswith("/api/bots/")
        and path.endswith("/webhook")
        and path.count("/") == 4
    )


def create_app(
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
    """Build the app around one `WebSession`."""
    manager = SessionManager(build, cwd=cwd, runner=runner)
    bot_store = BotStore(bots_dir)
    bot_secret_store = BotSecretStore(bot_store.db)
    approval_broker = ApprovalBroker(bot_store.db)
    from quartz.web.bot_executor import ApprovalGateBridge
    from quartz.web.telegram_adapter import TelegramAdapterManager

    approval_bridge = ApprovalGateBridge()

    async def _run_bot_wakeup(bot: BotSpec, event: WakeUpEvent) -> tuple[TurnStatus, str]:
        return await run_bot_wakeup(
            bot,
            event,
            manager=manager,
            bot_store=bot_store,
            approval_broker=approval_broker,
            approval_bridge=approval_bridge,
            get_sidebar=store,
            get_push_store=push_store,
        )

    bot_runner = BotRunner(
        bot_store,
        run_wakeup=_run_bot_wakeup,
    )
    async def _on_telegram_wakeup(event: WakeUpEvent) -> str | None:
        bot_runner.enqueue_wakeup(event)
        return None

    telegram_manager = TelegramAdapterManager(
        bot_store,
        bot_secret_store,
        approval_broker,
        on_wakeup=_on_telegram_wakeup,
    )
    should_run_bots = (
        enable_bot_runner
        if enable_bot_runner is not None
        else not os.environ.get("PYTEST_CURRENT_TEST")
    )

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """Start watchers on boot and close every live kernel on shutdown."""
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
                await telegram_manager.stop()
            with contextlib.suppress(Exception):
                await bot_runner.stop()
            with contextlib.suppress(Exception):
                await manager.aclose_all()
            with contextlib.suppress(Exception):
                from quartz.mcp.pool import close_shared_host_mcp_pool

                await asyncio.to_thread(close_shared_host_mcp_pool)
            with contextlib.suppress(Exception):
                from quartz.providers.http_pool import close_shared_async_http_clients

                await close_shared_async_http_clients()
            with contextlib.suppress(Exception):
                from quartz.storage.db import close_shared_dbs

                await asyncio.to_thread(close_shared_dbs)

    app = FastAPI(
        title="quartz web",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.manager = manager
    app.state.session = manager.current_session
    app.state.cwd = cwd
    app.state.telegram_manager = telegram_manager
    app.state.approval_broker = approval_broker

    store_ref: SidebarStore | None = None
    store_lock = threading.Lock()
    push_ref: PushStore | None = None
    push_lock = threading.Lock()

    def push_store() -> PushStore:
        nonlocal push_ref
        with push_lock:
            if push_ref is None:
                push_ref = PushStore()
            return push_ref

    def _on_push_event(_ws: WebSession, frame: dict[str, Any]) -> None:
        from quartz.settings import load_settings

        loaded = load_settings()
        if not should_send_push(loaded, frame):
            return
        payload = format_push_payload(frame)
        if payload is None:
            return
        ps = push_store()
        if ps.subscription_count() > 0:
            ps.send_async(payload)

    manager.set_push_hook(_on_push_event)

    def store() -> SidebarStore:
        """The sidebar state, loaded on first use."""
        nonlocal store_ref
        with store_lock:
            if store_ref is None:
                store_ref = SidebarStore.load()
            return store_ref

    manager.set_sidebar_provider(store)

    normalized_token = (
        auth_token.strip() if isinstance(auth_token, str) and auth_token.strip() else None
    )
    ctx = AppContext(
        manager=manager,
        sidebar=store,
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
        telegram_manager=telegram_manager,
    )
    app.state.ctx = ctx

    @app.middleware("http")
    async def _security_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.url.path.startswith("/api/"):
            if not _is_allowed_origin(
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
            candidate = extract_request_token(
                request,
                allow_query=request.url.path.startswith("/api/files/"),
            )
            if not verify_token(candidate, ctx.auth_token):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
        response = await call_next(request)
        if request.method == "GET" and response.status_code == 200:
            path = request.url.path
            if path.startswith("/assets/"):
                response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
            elif path in ("/", "/index.html"):
                response.headers.setdefault("Cache-Control", "no-cache")
        return response

    app.include_router(auth.create_router(ctx))
    app.include_router(bots.create_router(ctx))
    app.include_router(push.create_router(ctx))
    app.include_router(settings.create_router(ctx))
    app.include_router(sessions.create_router(ctx))
    app.include_router(files.create_router(ctx))
    app.include_router(metrics.create_router(ctx))
    app.include_router(ws.create_router(ctx))

    allowed = sorted(native_origins())
    app.add_middleware(GZipMiddleware, minimum_size=500)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization"],
        allow_credentials=True,
        max_age=600,
    )

    static = resolve_static_dir(static_dir)
    if static is not None:
        app.mount("/", StaticFiles(directory=str(static), html=True), name="spa")
    else:
        body = _MISSING_DEV if dev else _MISSING_BUILD.format(where=static_dir or "webapp/dist")

        @app.get("/")
        async def index() -> HTMLResponse:
            return HTMLResponse(body, status_code=200 if dev else 503)

    return app
