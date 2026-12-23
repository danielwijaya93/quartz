"""Bearer-token authentication for `quartz serve`."""

from __future__ import annotations

import contextlib
import dataclasses
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Literal

COOKIE_NAME = "quartz_token"


def default_server_config_path() -> Path:
    return (Path.home() / ".quartz" / "server.json").resolve()


def load_or_create_token(config_path: Path | None = None) -> str:
    """Load the persistent server bearer token or generate one on first run."""
    env_token = os.environ.get("QUARTZ_SERVER_TOKEN", "").strip()
    if env_token:
        return env_token

    path = config_path or default_server_config_path()
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except OSError, json.JSONDecodeError:
            data = {}

    token = str(data.get("token") or "").strip()
    if token:
        return token

    token = secrets.token_urlsafe(32)
    data["token"] = token
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(data, indent=2) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    return token


class ServerAuth:
    """Validates bearer tokens from headers, cookies, or query parameters."""

    def __init__(self, token: str | None, *, disabled: bool = False) -> None:
        self.token = (token or "").strip()
        self.disabled = disabled

    def is_valid(self, candidate: str | None) -> bool:
        if self.disabled:
            return True
        if not candidate or not self.token:
            return False
        return hmac.compare_digest(candidate.strip(), self.token)

    def extract_token(
        self,
        *,
        authorization: str | None = None,
        cookie_token: str | None = None,
        query_token: str | None = None,
    ) -> str | None:
        if authorization:
            parts = authorization.strip().split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                return parts[1].strip()
        if cookie_token:
            return cookie_token.strip()
        if query_token:
            return query_token.strip()
        return None

    def authorize(
        self,
        *,
        authorization: str | None = None,
        cookie_token: str | None = None,
        query_token: str | None = None,
    ) -> bool:
        if self.disabled:
            return True
        candidate = self.extract_token(
            authorization=authorization,
            cookie_token=cookie_token,
            query_token=query_token,
        )
        return self.is_valid(candidate)


DEFAULT_PREVIEW_TTL_SECONDS = 3600
_MAX_PREVIEW_TOKENS = 256


@dataclasses.dataclass(slots=True)
class PreviewGrant:
    """Short-lived, read-only authorization grant for `/p/<token>/<path>`."""

    cwd: Path
    rel_path: str
    scope_dir: Path
    scope: Literal["file", "dir"]
    expires_at_mono: float
    expires_at_wall: float


class PreviewTokenStore:
    """Bounded in-memory store for expiring read-only preview capability tokens."""

    def __init__(self, *, max_tokens: int = _MAX_PREVIEW_TOKENS, default_ttl: int = DEFAULT_PREVIEW_TTL_SECONDS) -> None:
        self._max_tokens = max_tokens
        self._default_ttl = default_ttl
        self._grants: dict[str, PreviewGrant] = {}

    def _prune(self, now_mono: float) -> None:
        expired = [tok for tok, grant in self._grants.items() if grant.expires_at_mono <= now_mono]
        for tok in expired:
            del self._grants[tok]
        while len(self._grants) >= self._max_tokens:
            oldest = next(iter(self._grants))
            del self._grants[oldest]

    def issue(
        self,
        cwd: Path,
        rel_path: str,
        *,
        scope: Literal["file", "dir"] = "file",
        ttl_seconds: int | None = None,
    ) -> tuple[str, PreviewGrant]:
        from quartz.server.files import resolve_workspace_path

        root = cwd.resolve()
        target = resolve_workspace_path(root, rel_path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {rel_path!r}")
        clean_rel = target.relative_to(root).as_posix()
        scope_dir = target.parent if scope == "dir" else target
        ttl = self._default_ttl if ttl_seconds is None else max(30, min(86400, int(ttl_seconds)))
        now_mono = time.monotonic()
        now_wall = time.time()
        self._prune(now_mono)
        token = secrets.token_urlsafe(24)
        grant = PreviewGrant(
            cwd=root,
            rel_path=clean_rel,
            scope_dir=scope_dir,
            scope=scope,
            expires_at_mono=now_mono + ttl,
            expires_at_wall=now_wall + ttl,
        )
        self._grants[token] = grant
        return token, grant

    def resolve(self, token: str, file_path: str) -> Path | None:
        from quartz.server.files import resolve_workspace_path

        if not token:
            return None
        grant = self._grants.get(token)
        if grant is None:
            return None
        if grant.expires_at_mono <= time.monotonic():
            self._grants.pop(token, None)
            return None
        raw = file_path.strip().lstrip("/")
        if not raw:
            return None
        try:
            target = resolve_workspace_path(grant.cwd, raw)
        except ValueError:
            return None
        if grant.scope == "file":
            expected = (grant.cwd / grant.rel_path).resolve()
            if target != expected:
                return None
        else:
            if not target.is_relative_to(grant.scope_dir):
                return None
            rel_parts = target.relative_to(grant.scope_dir).parts
            if any(part.startswith(".") for part in rel_parts):
                return None
        if not target.is_file():
            return None
        return target
