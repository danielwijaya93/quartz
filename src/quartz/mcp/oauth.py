"""OAuth 2.0 token storage and PKCE login flow for remote Streamable HTTP MCP servers."""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import os
import tempfile
import threading
import urllib.parse
import webbrowser
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mcp.client.auth import OAuthClientProvider
    from mcp.shared.auth import (
        AuthorizationCodeResult,
        OAuthClientInformationFull,
        OAuthToken,
    )

logger = logging.getLogger(__name__)

_MCP_AUTH_LOCK = threading.RLock()
_DEFAULT_TIMEOUT_S = 300.0


def default_mcp_auth_path() -> Path:
    """Return the path to Quartz's MCP OAuth token store (~/.quartz/mcp-auth.json)."""
    override = os.getenv("QUARTZ_MCP_AUTH_FILE")
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".quartz" / "mcp-auth.json").resolve()


def read_mcp_auth_json(path: Path | None = None) -> dict[str, Any]:
    """Read and parse mcp-auth.json under the module lock."""
    with _MCP_AUTH_LOCK:
        cfg = path or default_mcp_auth_path()
        if not cfg.is_file():
            return {}
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}


def write_mcp_auth_json(data: dict[str, Any], path: Path | None = None) -> Path:
    """Atomically write mcp-auth.json with 0o600 permissions under the module lock."""
    with _MCP_AUTH_LOCK:
        cfg = path or default_mcp_auth_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=cfg.parent,
                prefix=".mcp-auth.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                json.dump(data, tmp, indent=2)
                tmp.write("\n")
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, cfg)
            with contextlib.suppress(OSError):
                os.chmod(cfg, 0o600)
            return cfg
        except BaseException:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
            raise


def server_uses_static_auth(spec: dict[str, Any]) -> bool:
    """True when the server config already supplies a static Authorization header or x-api-key."""
    if spec.get("x-api-key"):
        return True
    headers = spec.get("headers")
    if isinstance(headers, dict):
        return any(str(k).lower() == "authorization" for k in headers)
    return False


def has_mcp_tokens(server: str, path: Path | None = None) -> bool:
    """Return True if stored OAuth tokens exist for `server`."""
    data = read_mcp_auth_json(path)
    entry = data.get(server)
    return isinstance(entry, dict) and isinstance(entry.get("tokens"), dict)


def delete_mcp_auth(server: str, path: Path | None = None) -> bool:
    """Remove stored OAuth tokens and client registration for `server`."""
    with _MCP_AUTH_LOCK:
        data = read_mcp_auth_json(path)
        if server not in data:
            return False
        del data[server]
        write_mcp_auth_json(data, path)
        return True


class FileTokenStorage:
    """Per-server TokenStorage backed by ~/.quartz/mcp-auth.json."""

    def __init__(self, server: str, url: str = "", path: Path | None = None) -> None:
        self._server = server
        self._url = url
        self._path = path

    def _read_entry(self) -> dict[str, Any]:
        data = read_mcp_auth_json(self._path)
        entry = data.get(self._server)
        return entry if isinstance(entry, dict) else {}

    def _update_entry(self, key: str, value: dict[str, Any]) -> None:
        with _MCP_AUTH_LOCK:
            data = read_mcp_auth_json(self._path)
            entry = data.get(self._server)
            if not isinstance(entry, dict):
                entry = {}
            if self._url:
                entry["url"] = self._url
            entry[key] = value
            data[self._server] = entry
            write_mcp_auth_json(data, self._path)

    async def get_tokens(self) -> OAuthToken | None:
        raw = self._read_entry().get("tokens")
        if not isinstance(raw, dict):
            return None
        from mcp.shared.auth import OAuthToken

        try:
            return OAuthToken.model_validate(raw)
        except Exception:
            return None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self._update_entry("tokens", tokens.model_dump(mode="json", exclude_none=True))

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        raw = self._read_entry().get("client_info")
        if not isinstance(raw, dict):
            return None
        from mcp.shared.auth import OAuthClientInformationFull

        try:
            return OAuthClientInformationFull.model_validate(raw)
        except Exception:
            return None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self._update_entry("client_info", client_info.model_dump(mode="json", exclude_none=True))


class _LocalOAuthCallbackServer:
    """Ephemeral 127.0.0.1 HTTP server that captures the OAuth redirect callback."""

    def __init__(self, timeout: float = _DEFAULT_TIMEOUT_S) -> None:
        self._timeout = timeout
        self._server: asyncio.AbstractServer | None = None
        self._future: asyncio.Future[AuthorizationCodeResult] | None = None
        self.redirect_uri: str = ""

    async def __aenter__(self) -> _LocalOAuthCallbackServer:
        loop = asyncio.get_running_loop()
        self._future = loop.create_future()
        self._server = await asyncio.start_server(self._handle_conn, "127.0.0.1", 0)
        sock = self._server.sockets[0]
        port = sock.getsockname()[1]
        self.redirect_uri = f"http://127.0.0.1:{port}/callback"
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            try:
                raw_line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            except TimeoutError:
                return
            if not raw_line:
                return
            # Drain HTTP request headers so closing the socket does not send a TCP RST.
            while True:
                try:
                    hdr = await asyncio.wait_for(reader.readline(), timeout=2.0)
                except TimeoutError:
                    break
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            parts = raw_line.decode("utf-8", errors="replace").split()
            target = parts[1] if len(parts) >= 2 else "/"
            parsed = urllib.parse.urlparse(target)
            params = urllib.parse.parse_qs(parsed.query)

            if "error" in params:
                err = params["error"][0]
                desc = params.get("error_description", [""])[0]
                body = f"<h1>Authorization failed</h1><p>{html.escape(err)}: {html.escape(desc)}</p>"
                self._send_html(writer, 400, body)
                await writer.drain()
                if self._future and not self._future.done():
                    self._future.set_exception(RuntimeError(f"MCP OAuth error: {err} {desc}".strip()))
            elif "code" in params:
                code = params["code"][0]
                state = params.get("state", [None])[0]
                iss = params.get("iss", [None])[0]
                body = "<h1>Quartz MCP Authorized</h1><p>You can close this tab and return to Quartz.</p>"
                self._send_html(writer, 200, body)
                await writer.drain()
                if self._future and not self._future.done():
                    from mcp.shared.auth import AuthorizationCodeResult

                    self._future.set_result(AuthorizationCodeResult(code=code, state=state, iss=iss))
            else:
                self._send_html(writer, 404, "<p>Waiting for OAuth callback...</p>")
                await writer.drain()
        except Exception as exc:
            if self._future and not self._future.done():
                self._future.set_exception(exc)
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    @staticmethod
    def _send_html(writer: asyncio.StreamWriter, status: int, body: str) -> None:
        reason = "OK" if status == 200 else "Bad Request" if status == 400 else "Not Found"
        payload = f"<!doctype html><html><body>{body}</body></html>".encode()
        resp = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: text/html; charset=utf-8\r\n"
            f"Content-Length: {len(payload)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii") + payload
        writer.write(resp)

    async def wait_for_code(self) -> AuthorizationCodeResult:
        if self._future is None:
            raise RuntimeError("Callback server was not started")
        return await asyncio.wait_for(self._future, timeout=self._timeout)


def build_oauth_provider(
    server: str,
    url: str,
    *,
    auth_path: Path | None = None,
    redirect_uri: str = "http://127.0.0.1:0/callback",
    redirect_handler: Callable[[str], Awaitable[None]] | None = None,
    callback_handler: Callable[[], Awaitable[AuthorizationCodeResult]] | None = None,
) -> OAuthClientProvider:
    """Build an OAuthClientProvider for `server`.

    When `redirect_handler` / `callback_handler` are omitted, cached tokens are used
    and refreshed automatically, and missing/unauthenticated sessions raise a clear
    actionable error instructing the user to run `quartz mcp login <server>`.
    """
    from mcp.client.auth import OAuthClientProvider
    from mcp.shared.auth import OAuthClientMetadata

    storage = FileTokenStorage(server, url=url, path=auth_path)
    metadata = OAuthClientMetadata(
        client_name=f"Quartz MCP ({server})",
        redirect_uris=[redirect_uri],  # type: ignore[list-item]
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )

    async def _non_interactive_redirect(_auth_url: str) -> None:
        raise RuntimeError(
            f"MCP server '{server}' requires OAuth login. "
            f"Run `quartz mcp login {server}` or `/mcp login {server}`."
        )

    async def _non_interactive_callback() -> AuthorizationCodeResult:
        raise RuntimeError(
            f"MCP server '{server}' requires interactive OAuth login. "
            f"Run `quartz mcp login {server}` or `/mcp login {server}`."
        )

    return OAuthClientProvider(
        server_url=url,
        client_metadata=metadata,
        storage=storage,
        redirect_handler=redirect_handler or _non_interactive_redirect,
        callback_handler=callback_handler or _non_interactive_callback,
    )


async def login_mcp_server(
    server: str,
    spec: dict[str, Any],
    *,
    auth_path: Path | None = None,
    open_browser: bool = True,
    timeout: float = _DEFAULT_TIMEOUT_S,
    on_auth_url: Callable[[str], None] | None = None,
) -> None:
    """Run an interactive OAuth 2.0 PKCE flow for a Streamable HTTP MCP server."""
    if "url" not in spec:
        raise ValueError(f"MCP server '{server}' is not an HTTP server (missing 'url').")
    url = str(spec["url"])

    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with _LocalOAuthCallbackServer(timeout=timeout) as cb:

        async def _redirect(auth_url: str) -> None:
            if on_auth_url is not None:
                on_auth_url(auth_url)
            if open_browser:
                with contextlib.suppress(Exception):
                    webbrowser.open(auth_url)

        oauth = build_oauth_provider(
            server,
            url,
            auth_path=auth_path,
            redirect_uri=cb.redirect_uri,
            redirect_handler=_redirect,
            callback_handler=cb.wait_for_code,
        )
        from quartz.mcp.config import expand_env_vars

        headers: dict[str, str] = {}
        if isinstance(spec.get("headers"), dict):
            headers.update({str(k): expand_env_vars(str(v)) for k, v in spec["headers"].items()})

        async with (
            httpx2.AsyncClient(
                headers=headers or None,
                auth=oauth,
                timeout=httpx2.Timeout(30.0, read=300.0),
            ) as http_client,
            streamable_http_client(url, http_client=http_client) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            await session.initialize()
