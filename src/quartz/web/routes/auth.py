"""Authentication routes (`/api/auth/*`)."""

from __future__ import annotations

import math
import threading
import time
from collections import deque

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from quartz.web.auth import AUTH_COOKIE_NAME, extract_request_token, verify_token
from quartz.web.context import AppContext, json_body
from quartz.web.schemas import AuthLoginRequest

_COOKIE_MAX_AGE = 30 * 24 * 3600
_LOGIN_MAX_FAILURES = 10
_LOGIN_WINDOW_S = 60.0
_MAX_TRACKED_CLIENTS = 1024


class _LoginRateLimiter:
    """Per-IP sliding-window throttle for failed login attempts."""

    def __init__(self, *, max_failures: int = _LOGIN_MAX_FAILURES, window_s: float = _LOGIN_WINDOW_S) -> None:
        self._max_failures = max(1, int(max_failures))
        self._window_s = max(1.0, float(window_s))
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}

    def retry_after_seconds(self, key: str, now: float | None = None) -> int | None:
        ts = time.monotonic() if now is None else now
        cutoff = ts - self._window_s
        with self._lock:
            bucket = self._failures.get(key)
            if not bucket:
                return None
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                self._failures.pop(key, None)
                return None
            if len(bucket) < self._max_failures:
                return None
            remaining = max(1.0, (bucket[0] + self._window_s) - ts)
            return math.ceil(remaining)

    def record_failure(self, key: str, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        cutoff = ts - self._window_s
        with self._lock:
            if len(self._failures) >= _MAX_TRACKED_CLIENTS and key not in self._failures:
                self._failures.clear()
            bucket = self._failures.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            bucket.append(ts)

    def record_success(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


def _client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",", 1)[0].strip()
    if forwarded:
        return forwarded
    client = request.client
    return client.host if client is not None and client.host else "unknown"


def _is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    return proto == "https"


def create_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    limiter = _LoginRateLimiter()

    @router.get("/api/auth/status")
    async def auth_status(request: Request) -> JSONResponse:
        if ctx.auth_token is None:
            return JSONResponse({"authEnabled": False, "authenticated": True})
        candidate = extract_request_token(request, allow_query=False)
        return JSONResponse(
            {
                "authEnabled": True,
                "authenticated": verify_token(candidate, ctx.auth_token),
            }
        )

    @router.post("/api/auth/login")
    async def auth_login(request: Request) -> JSONResponse:
        client_ip = _client_key(request)
        if ctx.auth_token is not None:
            retry_after = limiter.retry_after_seconds(client_ip)
            if retry_after is not None:
                return JSONResponse(
                    {"error": "Too many failed login attempts. Try again later."},
                    status_code=429,
                    headers={"Retry-After": str(retry_after)},
                )

        raw = await json_body(request)
        try:
            payload = AuthLoginRequest.model_validate(raw)
        except ValidationError:
            if ctx.auth_token is not None:
                limiter.record_failure(client_ip)
            return JSONResponse({"error": "Invalid token"}, status_code=401)

        if ctx.auth_token is not None and not verify_token(payload.token.strip(), ctx.auth_token):
            limiter.record_failure(client_ip)
            return JSONResponse({"error": "Invalid token"}, status_code=401)

        limiter.record_success(client_ip)
        response = JSONResponse({"ok": True})
        if ctx.auth_token is not None:
            response.set_cookie(
                key=AUTH_COOKIE_NAME,
                value=ctx.auth_token,
                max_age=_COOKIE_MAX_AGE,
                httponly=True,
                secure=_is_https_request(request),
                samesite="lax",
                path="/",
            )
        return response

    @router.post("/api/auth/logout")
    async def auth_logout() -> JSONResponse:
        response = JSONResponse({"ok": True})
        response.delete_cookie(key=AUTH_COOKIE_NAME, path="/")
        return response

    return router
