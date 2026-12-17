"""Starlette ASGI application for `quartz serve` (PTY Terminal + Workspaces + Files + Notifications)."""

from __future__ import annotations

import asyncio
import contextlib
import mimetypes
import socket
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from quartz import __version__
from quartz.server.auth import COOKIE_NAME, ServerAuth
from quartz.server.events import EventBroker
from quartz.server.files import (
    MAX_UPLOAD_BYTES,
    browse_directories,
    list_recent_workspaces,
    list_workspace_files,
    resolve_workspace_path,
    save_uploaded_file,
)
from quartz.server.terminal import TerminalManager

STATIC_DIR = Path(__file__).resolve().parent / "static"
_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


_PUBLIC_PATHS = frozenset({"/", "/api/health", "/api/auth/login", "/api/auth/logout"})
_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _unauthorized() -> JSONResponse:
    return JSONResponse({"error": "Unauthorized"}, status_code=401)


def _escape_disposition_filename(name: str) -> str:
    return name.replace("\r", "").replace("\n", "").replace("\\", "\\\\").replace('"', '\\"')


def _is_same_origin(origin_or_referer: str, request: Request) -> bool:
    parsed = urlsplit(origin_or_referer)
    if not parsed.scheme or not parsed.netloc:
        return False
    host = request.headers.get("host", "")
    if not host:
        return False
    return parsed.scheme.lower() == request.url.scheme.lower() and parsed.netloc.lower() == host.lower()


def _csrf_allowed(request: Request) -> bool:
    """Reject cross-origin state-changing requests authenticated via cookie."""
    if request.method not in _STATE_CHANGING_METHODS:
        return True
    if request.headers.get("authorization"):
        return True
    if not request.cookies.get(COOKIE_NAME):
        return True
    origin = request.headers.get("origin")
    if origin:
        return _is_same_origin(origin, request)
    referer = request.headers.get("referer")
    if referer:
        return _is_same_origin(referer, request)
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    return sec_fetch_site != "cross-site"


async def _serve_file_under(cwd: Path, rel_path: str, *, inline: bool) -> Response:
    try:
        target = resolve_workspace_path(cwd, rel_path)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if not target.is_file():
        return JSONResponse({"error": "File not found"}, status_code=404)
    media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    if inline:
        safe_name = _escape_disposition_filename(target.name)
        headers = {
            "Content-Disposition": f'inline; filename="{safe_name}"',
            "Content-Security-Policy": "sandbox",
            "X-Content-Type-Options": "nosniff",
        }
        return FileResponse(target, media_type=media_type, headers=headers)
    return FileResponse(target, media_type=media_type, filename=target.name)


class _ServerRoutes:
    """Route handlers for `quartz serve`."""

    def __init__(
        self,
        terminals: TerminalManager,
        broker: EventBroker,
        auth: ServerAuth,
        *,
        sessions_dir: Path | None = None,
    ) -> None:
        self.terminals = terminals
        self.broker = broker
        self.auth = auth
        self.sessions_dir = sessions_dir

    def _authorized(self, request: Request) -> bool:
        return self.auth.authorize(
            authorization=request.headers.get("authorization"),
            cookie_token=request.cookies.get(COOKIE_NAME),
            query_token=request.query_params.get("token"),
        )

    async def index(self, _request: Request) -> Response:
        return FileResponse(
            STATIC_DIR / "index.html",
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    async def health(self, _request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "version": __version__, "auth_required": not self.auth.disabled})

    async def auth_login(self, request: Request) -> JSONResponse:
        if self.auth.disabled:
            return JSONResponse({"ok": True, "auth_required": False})
        try:
            body = await request.json()
        except Exception:
            body = {}
        token = str(body.get("token") or "").strip() if isinstance(body, dict) else ""
        if not self.auth.is_valid(token):
            return JSONResponse({"ok": False, "error": "Invalid token"}, status_code=401)
        resp = JSONResponse({"ok": True, "auth_required": True})
        resp.set_cookie(
            COOKIE_NAME,
            token,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=60 * 60 * 24 * 365,
        )
        return resp

    async def auth_logout(self, _request: Request) -> JSONResponse:
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE_NAME, path="/")
        return resp

    async def info(self, _request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "version": __version__,
                "hostname": socket.gethostname(),
                "default_cwd": str(self.terminals.default_cwd),
                "home": str(Path.home().resolve()),
                "auth_required": not self.auth.disabled,
            }
        )

    async def stream_notifications(self, _request: Request) -> Response:
        return StreamingResponse(
            self.broker.subscribe_notifications(),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    async def recent_workspaces(self, _request: Request) -> JSONResponse:
        items = await asyncio.to_thread(
            list_recent_workspaces,
            default_cwd=self.terminals.default_cwd,
            sessions_dir=self.sessions_dir,
        )
        return JSONResponse({"workspaces": items})

    async def browse_workspaces(self, request: Request) -> JSONResponse:
        raw_path = request.query_params.get("path")
        try:
            listing = await asyncio.to_thread(browse_directories, raw_path)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except OSError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(listing)

    async def list_terminals(self, _request: Request) -> JSONResponse:
        return JSONResponse({"terminals": self.terminals.list_terminals()})

    async def create_terminal(self, request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        try:
            term = self.terminals.create(
                cwd=body.get("cwd"),
                cols=int(body.get("cols") or 80),
                rows=int(body.get("rows") or 24),
            )
        except (FileNotFoundError, ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(
            {"term_id": term.term_id, "cwd": str(term.cwd), "cols": term.cols, "rows": term.rows, "alive": term.alive},
            status_code=201,
        )

    async def delete_terminal(self, request: Request) -> JSONResponse:
        return JSONResponse({"killed": self.terminals.kill(request.path_params["term_id"])})

    async def dismiss_terminal(self, request: Request) -> JSONResponse:
        if not self.terminals.dismiss(request.path_params["term_id"]):
            return JSONResponse({"error": "Terminal not found"}, status_code=404)
        return JSONResponse({"ok": True})

    async def stream_terminal(self, request: Request) -> Response:
        raw_seq = request.headers.get("last-event-id") or request.query_params.get("after_seq")
        after_seq: int | None = None
        if raw_seq:
            with contextlib.suppress(ValueError):
                after_seq = int(raw_seq.strip())
        return StreamingResponse(
            self.terminals.subscribe(request.path_params["term_id"], after_seq=after_seq),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    async def terminal_input(self, request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        data = str(body.get("data") or "") if isinstance(body, dict) else ""
        try:
            self.terminals.write_input(request.path_params["term_id"], data)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True})

    async def terminal_resize(self, request: Request) -> JSONResponse:
        try:
            body = await request.json()
            cols = int(body.get("cols", 80))
            rows = int(body.get("rows", 24))
        except Exception:
            return JSONResponse({"error": "Invalid cols/rows"}, status_code=400)
        try:
            self.terminals.resize(request.path_params["term_id"], cols, rows)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse({"ok": True})

    async def terminal_upload(self, request: Request) -> JSONResponse:
        term_id = request.path_params["term_id"]
        term = self.terminals.get(term_id)
        if term is None:
            return JSONResponse({"error": "Terminal not found"}, status_code=404)
        form = await request.form()
        uploaded: list[dict[str, Any]] = []
        try:
            for _key, value in form.multi_items():
                if not isinstance(value, UploadFile):
                    continue
                chunks = bytearray()
                limit = MAX_UPLOAD_BYTES
                while True:
                    chunk = await value.read(1024 * 1024)
                    if not chunk:
                        break
                    chunks.extend(chunk)
                    if len(chunks) > limit:
                        return JSONResponse(
                            {"error": f"File exceeds {limit // (1024 * 1024)} MiB limit"},
                            status_code=400,
                        )
                try:
                    saved = await asyncio.to_thread(
                        save_uploaded_file, term.cwd, value.filename or "upload.bin", bytes(chunks)
                    )
                except ValueError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=400)
                uploaded.append(saved.to_dict(term_id))
        finally:
            await form.close()
        if not uploaded:
            return JSONResponse({"error": "No files provided"}, status_code=400)
        if request.query_params.get("inject", "1") != "0" and term.alive:
            parts: list[str] = []
            for f in uploaded:
                rel = str(f["rel_path"])
                if any(ch.isspace() for ch in rel) or any(ch in rel for ch in "()[]\"'"):
                    parts.append(f'@"{rel.replace(chr(34), chr(92) + chr(34))}"')
                else:
                    parts.append(f"@{rel}")
            mentions = " ".join(parts) + " "
            with contextlib.suppress(OSError, ValueError):
                self.terminals.write_input(term_id, mentions)
        return JSONResponse({"files": uploaded}, status_code=201)

    async def terminal_files(self, request: Request) -> JSONResponse:
        term_id = request.path_params["term_id"]
        term = self.terminals.get(term_id)
        if term is None:
            return JSONResponse({"error": "Terminal not found"}, status_code=404)
        subpath = request.query_params.get("path", "")
        try:
            listing = await asyncio.to_thread(list_workspace_files, term.cwd, term_id, subpath=subpath)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(listing)

    async def terminal_download(self, request: Request) -> Response:
        term = self.terminals.get(request.path_params["term_id"])
        if term is None:
            return JSONResponse({"error": "Terminal not found"}, status_code=404)
        rel_path = request.query_params.get("path", "")
        if not rel_path:
            return JSONResponse({"error": "Missing path parameter"}, status_code=400)
        return await _serve_file_under(term.cwd, rel_path, inline=False)

    async def terminal_preview(self, request: Request) -> Response:
        term = self.terminals.get(request.path_params["term_id"])
        if term is None:
            return JSONResponse({"error": "Terminal not found"}, status_code=404)
        return await _serve_file_under(term.cwd, request.path_params["file_path"], inline=True)


class _AuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: Any, handlers: _ServerRoutes) -> None:
        super().__init__(app)
        self._handlers = handlers

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path
        if path in _PUBLIC_PATHS or path.startswith("/static/"):
            return await call_next(request)
        if not self._handlers._authorized(request):
            return _unauthorized()
        if not self._handlers.auth.disabled and not _csrf_allowed(request):
            return JSONResponse({"error": "Cross-origin request blocked"}, status_code=403)
        return await call_next(request)


class _NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Any) -> Response:
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


def create_app(
    terminals: TerminalManager,
    broker: EventBroker,
    auth: ServerAuth,
    *,
    sessions_dir: Path | None = None,
) -> Starlette:
    """Create the Starlette ASGI app for `quartz serve`."""
    handlers = _ServerRoutes(terminals=terminals, broker=broker, auth=auth, sessions_dir=sessions_dir)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            broker.close()
            await terminals.close_all()

    routes = [
        Route("/", handlers.index, methods=["GET"]),
        Route("/api/health", handlers.health, methods=["GET"]),
        Route("/api/auth/login", handlers.auth_login, methods=["POST"]),
        Route("/api/auth/logout", handlers.auth_logout, methods=["POST"]),
        Route("/api/info", handlers.info, methods=["GET"]),
        Route("/api/notifications/stream", handlers.stream_notifications, methods=["GET"]),
        Route("/api/workspaces/recent", handlers.recent_workspaces, methods=["GET"]),
        Route("/api/workspaces/browse", handlers.browse_workspaces, methods=["GET"]),
        Route("/api/terminals", handlers.list_terminals, methods=["GET"]),
        Route("/api/terminals", handlers.create_terminal, methods=["POST"]),
        Route("/api/terminals/{term_id}", handlers.delete_terminal, methods=["DELETE"]),
        Route("/api/terminals/{term_id}/dismiss", handlers.dismiss_terminal, methods=["POST"]),
        Route("/api/terminals/{term_id}/stream", handlers.stream_terminal, methods=["GET"]),
        Route("/api/terminals/{term_id}/input", handlers.terminal_input, methods=["POST"]),
        Route("/api/terminals/{term_id}/resize", handlers.terminal_resize, methods=["POST"]),
        Route("/api/terminals/{term_id}/upload", handlers.terminal_upload, methods=["POST"]),
        Route("/api/terminals/{term_id}/files", handlers.terminal_files, methods=["GET"]),
        Route("/api/terminals/{term_id}/files/download", handlers.terminal_download, methods=["GET"]),
        Route("/api/terminals/{term_id}/preview/{file_path:path}", handlers.terminal_preview, methods=["GET"]),
        Mount("/static", _NoCacheStaticFiles(directory=str(STATIC_DIR)), name="static"),
    ]
    return Starlette(
        routes=routes,
        middleware=[Middleware(_AuthMiddleware, handlers=handlers)],
        lifespan=lifespan,
    )
