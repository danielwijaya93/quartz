"""Bearer-token authentication for `quartz serve`."""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import secrets
from pathlib import Path
from typing import Any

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
        except (OSError, json.JSONDecodeError):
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
