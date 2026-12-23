"""Starlette ASGI application for `quartz serve` (PTY Terminal + Workspaces + Files + Notifications)."""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit

from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from quartz import __version__
from quartz.server.auth import COOKIE_NAME, PreviewTokenStore, ServerAuth
from quartz.server.events import EventBroker
from quartz.server.files import (
    MAX_UPLOAD_BYTES,
    browse_directories,
    guess_server_mime_type,
    list_recent_workspaces,
    list_workspace_files,
    resolve_workspace_path,
    save_uploaded_stream,
)
from quartz.server.terminal import MAX_INPUT_BYTES, TerminalManager
from quartz.server.types import (
    ArtifactListPayload,
    AuthErrorPayload,
    AuthStatusPayload,
    ErrorPayload,
    HealthPayload,
    OkPayload,
    PreviewLinkPayload,
    RecentWorkspacesPayload,
    ServerInfoPayload,
    TerminalCreatePayload,
    TerminalKillPayload,
    TerminalListPayload,
    UploadedFilePayload,
    UploadResponsePayload,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


_PUBLIC_PATHS = frozenset({"/", "/api/health", "/api/auth/login", "/api/auth/logout"})
_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_MULTIPART_OVERHEAD_BYTES = 1024 * 1024  # 1 MiB slack for multipart boundaries/headers


class _UploadTooLargeError(Exception):
    """Raised when a streamed upload body exceeds the allowed byte budget."""


def _error(message: str, status_code: int) -> JSONResponse:
    payload: ErrorPayload = {"error": message}
    return JSONResponse(payload, status_code=status_code)


def _unauthorized() -> JSONResponse:
    return _error("Unauthorized", 401)


def _escape_disposition_filename(name: str) -> str:
    return name.replace("\r", "").replace("\n", "").replace("\\", "\\\\").replace('"', '\\"')


def _is_https_request(request: Request) -> bool:
    if request.url.scheme.lower() == "https":
        return True
    forwarded = request.headers.get("x-forwarded-proto", "")
    first_proto = forwarded.split(",", 1)[0].strip().lower()
    return first_proto == "https"


def _has_bearer_auth(request: Request) -> bool:
    auth_header = request.headers.get("authorization", "")
    parts = auth_header.strip().split(None, 1)
    return len(parts) == 2 and parts[0].lower() == "bearer" and bool(parts[1].strip())


def _is_same_origin(origin_or_referer: str, request: Request) -> bool:
    parsed = urlsplit(origin_or_referer)
    if not parsed.scheme or not parsed.netloc:
        return False
    host = request.headers.get("host", "")
    if not host:
        return False
    effective_scheme = "https" if _is_https_request(request) else request.url.scheme.lower()
    return parsed.scheme.lower() == effective_scheme and parsed.netloc.lower() == host.lower()


def _csrf_allowed(request: Request) -> bool:
    """Reject cross-origin state-changing requests authenticated via cookie."""
    if request.method not in _STATE_CHANGING_METHODS:
        return True
    if _has_bearer_auth(request):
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


async def _serve_resolved_file(
    target: Path,
    *,
    inline: bool,
    extra_headers: dict[str, str] | None = None,
) -> Response:
    media_type = guess_server_mime_type(target.name, target.suffix)
    if inline:
        safe_name = _escape_disposition_filename(target.name)
        headers = {
            "Content-Disposition": f'inline; filename="{safe_name}"',
            "Content-Security-Policy": "sandbox allow-scripts",
            "X-Content-Type-Options": "nosniff",
        }
        if extra_headers:
            headers.update(extra_headers)
        return FileResponse(target, media_type=media_type, headers=headers)
    return FileResponse(target, media_type=media_type, filename=target.name)


async def _serve_file_under(cwd: Path, rel_path: str, *, inline: bool) -> Response:
    def _resolve() -> tuple[Path, bool]:
        resolved = resolve_workspace_path(cwd, rel_path)
        return resolved, resolved.is_file()

    try:
        target, is_file = await asyncio.to_thread(_resolve)
    except ValueError as exc:
        return _error(str(exc), 400)
    if not is_file:
        return _error("File not found", 404)
    return await _serve_resolved_file(target, inline=inline)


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
        self.preview_tokens = PreviewTokenStore()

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
        payload: HealthPayload = {"ok": True, "version": __version__, "auth_required": not self.auth.disabled}
        return JSONResponse(payload)

    async def auth_login(self, request: Request) -> JSONResponse:
        if self.auth.disabled:
            disabled_payload: AuthStatusPayload = {"ok": True, "auth_required": False}
            return JSONResponse(disabled_payload)
        try:
            body = await request.json()
        except Exception:
            body = {}
        token = str(body.get("token") or "").strip() if isinstance(body, dict) else ""
        if not self.auth.is_valid(token):
            err_payload: AuthErrorPayload = {"ok": False, "error": "Invalid token"}
            return JSONResponse(err_payload, status_code=401)
        ok_payload: AuthStatusPayload = {"ok": True, "auth_required": True}
        resp = JSONResponse(ok_payload)
        resp.set_cookie(
            COOKIE_NAME,
            token,
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
            path="/",
            max_age=60 * 60 * 24 * 365,
        )
        return resp

    async def auth_logout(self, request: Request) -> JSONResponse:
        if not self.auth.disabled and not _csrf_allowed(request):
            return _error("Cross-origin request blocked", 403)
        payload: OkPayload = {"ok": True}
        resp = JSONResponse(payload)
        resp.delete_cookie(COOKIE_NAME, path="/", secure=_is_https_request(request))
        return resp

    async def info(self, _request: Request) -> JSONResponse:
        payload: ServerInfoPayload = {
            "version": __version__,
            "hostname": socket.gethostname(),
            "default_cwd": str(self.terminals.default_cwd),
            "home": str(Path.home().resolve()),
            "auth_required": not self.auth.disabled,
        }
        return JSONResponse(payload)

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
        payload: RecentWorkspacesPayload = {"workspaces": items}
        return JSONResponse(payload)

    async def browse_workspaces(self, request: Request) -> JSONResponse:
        raw_path = request.query_params.get("path")
        try:
            listing = await asyncio.to_thread(browse_directories, raw_path)
        except FileNotFoundError as exc:
            return _error(str(exc), 404)
        except OSError as exc:
            return _error(str(exc), 400)
        return JSONResponse(listing)

    async def list_terminals(self, _request: Request) -> JSONResponse:
        payload: TerminalListPayload = {"terminals": self.terminals.list_terminals()}
        return JSONResponse(payload)

    async def create_terminal(self, request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        try:
            term = await self.terminals.async_create(
                cwd=body.get("cwd"),
                cols=int(body.get("cols") or 80),
                rows=int(body.get("rows") or 24),
            )
        except (FileNotFoundError, ValueError, TypeError, OSError) as exc:
            return _error(str(exc), 400)
        payload: TerminalCreatePayload = {
            "term_id": term.term_id,
            "cwd": str(term.cwd),
            "cols": term.cols,
            "rows": term.rows,
            "alive": term.alive,
        }
        return JSONResponse(payload, status_code=201)

    async def delete_terminal(self, request: Request) -> JSONResponse:
        payload: TerminalKillPayload = {"killed": self.terminals.kill(request.path_params["term_id"])}
        return JSONResponse(payload)

    async def dismiss_terminal(self, request: Request) -> JSONResponse:
        if not self.terminals.dismiss(request.path_params["term_id"]):
            return _error("Terminal not found", 404)
        payload: OkPayload = {"ok": True}
        return JSONResponse(payload)

    async def stream_terminal(self, request: Request) -> Response:
        term_id = request.path_params["term_id"]
        if self.terminals.get(term_id) is None:
            return _error("Terminal not found", 404)
        raw_seq = request.headers.get("last-event-id") or request.query_params.get("after_seq")
        after_seq: int | None = None
        if raw_seq:
            with contextlib.suppress(ValueError):
                after_seq = int(raw_seq.strip())
        return StreamingResponse(
            self.terminals.subscribe(term_id, after_seq=after_seq),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    async def terminal_input(self, request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return _error("Invalid JSON body", 400)
        data = str(body.get("data") or "") if isinstance(body, dict) else ""
        if len(data.encode("utf-8")) > MAX_INPUT_BYTES:
            return _error(f"Input exceeds {MAX_INPUT_BYTES // (1024 * 1024)} MiB limit", 413)
        try:
            await self.terminals.async_write_input(request.path_params["term_id"], data)
        except FileNotFoundError as exc:
            return _error(str(exc), 404)
        except (ValueError, OSError, TimeoutError) as exc:
            return _error(str(exc), 400)
        return JSONResponse({"ok": True})

    async def terminal_resize(self, request: Request) -> JSONResponse:
        try:
            body = await request.json()
            cols = int(body.get("cols", 80))
            rows = int(body.get("rows", 24))
        except Exception:
            return _error("Invalid cols/rows", 400)
        try:
            self.terminals.resize(request.path_params["term_id"], cols, rows)
        except FileNotFoundError as exc:
            return _error(str(exc), 404)
        return JSONResponse({"ok": True})

    async def terminal_upload(self, request: Request) -> JSONResponse:
        term_id = request.path_params["term_id"]
        term = self.terminals.get(term_id)
        if term is None:
            return _error("Terminal not found", 404)
        max_body_bytes = MAX_UPLOAD_BYTES + _MULTIPART_OVERHEAD_BYTES
        raw_cl = request.headers.get("content-length", "").strip()
        if raw_cl.isdigit() and int(raw_cl) > max_body_bytes:
            return _error(f"Upload exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB limit", 413)
        received_bytes = 0
        orig_receive = request.receive

        async def _bounded_receive() -> Message:
            nonlocal received_bytes
            message = await orig_receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > max_body_bytes:
                    raise _UploadTooLargeError()
            return message

        bounded_request = Request(request.scope, receive=_bounded_receive)
        try:
            form = await bounded_request.form()
        except _UploadTooLargeError:
            return _error(f"Upload exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB limit", 413)
        uploaded: list[UploadedFilePayload] = []
        try:
            for _key, value in form.multi_items():
                if not isinstance(value, UploadFile):
                    continue
                try:
                    saved = await save_uploaded_stream(
                        term.cwd,
                        value.filename or "upload.bin",
                        value.read,
                        max_bytes=MAX_UPLOAD_BYTES,
                    )
                except ValueError as exc:
                    return _error(str(exc), 400)
                uploaded.append(saved.to_dict(term_id))
        finally:
            await form.close()
        if not uploaded:
            return _error("No files provided", 400)
        if request.query_params.get("inject", "1") != "0" and term.alive:
            parts: list[str] = []
            for f in uploaded:
                rel = f["rel_path"]
                if any(ch.isspace() for ch in rel) or any(ch in rel for ch in "()[]\"'"):
                    parts.append(f'@"{rel.replace(chr(34), chr(92) + chr(34))}"')
                else:
                    parts.append(f"@{rel}")
            mentions = " ".join(parts) + " "
            with contextlib.suppress(OSError, ValueError, TimeoutError):
                await self.terminals.async_write_input(term_id, mentions)
        payload: UploadResponsePayload = {"files": uploaded}
        return JSONResponse(payload, status_code=201)

    async def terminal_files(self, request: Request) -> JSONResponse:
        term_id = request.path_params["term_id"]
        term = self.terminals.get(term_id)
        if term is None:
            return _error("Terminal not found", 404)
        subpath = request.query_params.get("path", "")
        try:
            listing = await asyncio.to_thread(list_workspace_files, term.cwd, term_id, subpath=subpath)
        except FileNotFoundError as exc:
            return _error(str(exc), 404)
        except ValueError as exc:
            return _error(str(exc), 400)
        return JSONResponse(listing)

    async def terminal_download(self, request: Request) -> Response:
        term = self.terminals.get(request.path_params["term_id"])
        if term is None:
            return _error("Terminal not found", 404)
        rel_path = request.query_params.get("path", "")
        if not rel_path:
            return _error("Missing path parameter", 400)
        return await _serve_file_under(term.cwd, rel_path, inline=False)

    async def terminal_artifacts(self, request: Request) -> JSONResponse:
        term = self.terminals.get(request.path_params["term_id"])
        if term is None:
            return _error("Terminal not found", 404)
        payload: ArtifactListPayload = {"artifacts": list(term.artifacts)}
        return JSONResponse(payload)

    async def terminal_preview(self, request: Request) -> Response:
        term = self.terminals.get(request.path_params["term_id"])
        if term is None:
            return _error("Terminal not found", 404)
        return await _serve_file_under(term.cwd, request.path_params["file_path"], inline=True)

    async def create_preview_link(self, request: Request) -> JSONResponse:
        term = self.terminals.get(request.path_params["term_id"])
        if term is None:
            return _error("Terminal not found", 404)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        raw_path = str(body.get("path") or "").strip()
        if not raw_path:
            return _error("Missing path", 400)
        raw_scope = str(body.get("scope") or "file").strip().lower()
        scope: Literal["file", "dir"] = "dir" if raw_scope == "dir" else "file"
        raw_ttl = body.get("ttl_seconds")
        ttl_seconds: int | None = None
        if raw_ttl is not None:
            try:
                ttl_seconds = int(raw_ttl)
            except TypeError, ValueError:
                return _error("Invalid ttl_seconds", 400)
        try:
            token, grant = await asyncio.to_thread(
                self.preview_tokens.issue, term.cwd, raw_path, scope=scope, ttl_seconds=ttl_seconds
            )
        except ValueError as exc:
            return _error(str(exc), 400)
        except FileNotFoundError as exc:
            return _error(str(exc), 404)
        payload: PreviewLinkPayload = {
            "url": f"/p/{token}/{quote(grant.rel_path, safe='/')}",
            "expires_at": grant.expires_at_wall,
            "scope": grant.scope,
        }
        return JSONResponse(payload, status_code=201)

    async def serve_scoped_preview(self, request: Request) -> Response:
        token = request.path_params["token"]
        file_path = request.path_params["file_path"]
        target = await asyncio.to_thread(self.preview_tokens.resolve, token, file_path)
        if target is None:
            return _error("Preview link expired or not found", 404)
        return await _serve_resolved_file(
            target,
            inline=True,
            extra_headers={
                "Referrer-Policy": "no-referrer",
                "Cache-Control": "private, max-age=60",
            },
        )


class _AuthMiddleware:
    """Pure ASGI auth and CSRF middleware (avoids BaseHTTPMiddleware streaming overhead)."""

    def __init__(self, app: ASGIApp, handlers: _ServerRoutes) -> None:
        self.app = app
        self._handlers = handlers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = request.url.path
        if path in _PUBLIC_PATHS or path.startswith(("/static/", "/p/")):
            await self.app(scope, receive, send)
            return
        if not self._handlers._authorized(request):
            response = _unauthorized()
            await response(scope, receive, send)
            return
        if not self._handlers.auth.disabled and not _csrf_allowed(request):
            response = _error("Cross-origin request blocked", 403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class _NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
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
        Route("/api/terminals/{term_id}/artifacts", handlers.terminal_artifacts, methods=["GET"]),
        Route("/api/terminals/{term_id}/files", handlers.terminal_files, methods=["GET"]),
        Route("/api/terminals/{term_id}/files/download", handlers.terminal_download, methods=["GET"]),
        Route("/api/terminals/{term_id}/preview-link", handlers.create_preview_link, methods=["POST"]),
        Route("/api/terminals/{term_id}/preview/{file_path:path}", handlers.terminal_preview, methods=["GET"]),
        Route("/p/{token}/{file_path:path}", handlers.serve_scoped_preview, methods=["GET"]),
        Mount("/static", _NoCacheStaticFiles(directory=str(STATIC_DIR)), name="static"),
    ]
    return Starlette(
        routes=routes,
        middleware=[Middleware(_AuthMiddleware, handlers=handlers)],
        lifespan=lifespan,
    )
