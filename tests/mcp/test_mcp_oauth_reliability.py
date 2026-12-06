"""Tests for MCP OAuth token storage, ${VAR} expansion, HTTP retries, and login/logout."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from quartz.core.commands.mcp_cmds import cmd_mcp
from quartz.mcp.client import (
    _build_retry_transport,
    expand_env_vars,
    invalidate_mcp_tool_cache,
    load_mcp_tool_cache,
    save_mcp_tool_cache,
)
from quartz.mcp.oauth import (
    FileTokenStorage,
    build_oauth_provider,
    delete_mcp_auth,
    has_mcp_tokens,
    server_uses_static_auth,
)


@pytest.mark.asyncio
async def test_file_token_storage_roundtrip_and_permissions(tmp_path: Path) -> None:
    auth_path = tmp_path / "mcp-auth.json"
    storage = FileTokenStorage("sentry", url="https://mcp.sentry.dev/mcp", path=auth_path)

    assert await storage.get_tokens() is None
    assert await storage.get_client_info() is None
    assert not has_mcp_tokens("sentry", path=auth_path)

    token = OAuthToken(access_token="tok-123", token_type="Bearer", refresh_token="ref-456")
    await storage.set_tokens(token)

    client_info = OAuthClientInformationFull(
        client_id="cid-abc",
        redirect_uris=["http://127.0.0.1:9999/callback"],  # type: ignore[list-item]
    )
    await storage.set_client_info(client_info)

    assert has_mcp_tokens("sentry", path=auth_path)
    loaded_tok = await storage.get_tokens()
    loaded_cli = await storage.get_client_info()
    assert loaded_tok is not None and loaded_tok.access_token == "tok-123"
    assert loaded_cli is not None and loaded_cli.client_id == "cid-abc"

    if os.name == "posix":
        mode = stat.S_IMODE(auth_path.stat().st_mode)
        assert mode == 0o600

    assert delete_mcp_auth("sentry", path=auth_path) is True
    assert delete_mcp_auth("sentry", path=auth_path) is False
    assert not has_mcp_tokens("sentry", path=auth_path)


def test_server_uses_static_auth() -> None:
    assert server_uses_static_auth({"url": "https://x.com", "x-api-key": "k"}) is True
    assert server_uses_static_auth({"url": "https://x.com", "headers": {"Authorization": "Bearer a"}}) is True
    assert server_uses_static_auth({"url": "https://x.com", "headers": {"authorization": "Bearer a"}}) is True
    assert server_uses_static_auth({"url": "https://x.com", "headers": {"X-Custom": "1"}}) is False
    assert server_uses_static_auth({"url": "https://x.com"}) is False


@pytest.mark.asyncio
async def test_non_interactive_oauth_provider_gives_actionable_error(tmp_path: Path) -> None:
    auth_path = tmp_path / "mcp-auth.json"
    provider = build_oauth_provider("sentry", "https://mcp.sentry.dev/mcp", auth_path=auth_path)
    assert provider.context.redirect_handler is not None
    with pytest.raises(RuntimeError, match="quartz mcp login sentry"):
        await provider.context.redirect_handler("https://auth.example.com")


def test_expand_env_vars() -> None:
    env = {"API_KEY": "secret-1", "HOST": "example.com"}
    assert expand_env_vars("Bearer ${API_KEY}", env) == "Bearer secret-1"
    assert expand_env_vars("https://${HOST}/${MISSING}", env) == "https://example.com/${MISSING}"


@pytest.mark.asyncio
async def test_retry_transport_retries_transient_status() -> None:
    calls = 0

    class _FakeInner(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            if calls < 3:
                return httpx2.Response(503, request=request)
            return httpx2.Response(200, request=request, content=b"ok")

        async def aclose(self) -> None:
            return None

    transport = _build_retry_transport(max_retries=2, base_delay=0.0)
    transport._inner = _FakeInner()
    req = httpx2.Request("POST", "https://example.com/mcp")
    resp = await transport.handle_async_request(req)
    assert resp.status_code == 200
    assert calls == 3


def test_invalidate_mcp_tool_cache_removes_only_target_server(tmp_path: Path) -> None:
    cache_path = tmp_path / "mcp_cache.json"
    save_mcp_tool_cache(
        {
            "a": [{"name": "t1", "description": "", "args": []}],
            "b": [{"name": "t2", "description": "", "args": []}],
        },
        cache_path=cache_path,
    )
    invalidate_mcp_tool_cache("a", cache_path=cache_path)
    cache = load_mcp_tool_cache(cache_path=cache_path)
    assert "a" not in cache
    assert "b" in cache


@pytest.mark.asyncio
async def test_cmd_mcp_login_and_logout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "mcp.json"
    auth_path = tmp_path / "mcp-auth.json"
    monkeypatch.setenv("MCP_CONFIG", str(cfg_path))
    monkeypatch.setenv("QUARTZ_MCP_AUTH_FILE", str(auth_path))

    rt = SimpleNamespace(kernel=None)
    await cmd_mcp(rt, "add remote --url https://example.com/mcp")  # type: ignore[arg-type]

    with patch("quartz.core.commands.mcp_cmds.login_mcp_server", new=AsyncMock()) as mock_login:
        res = await cmd_mcp(rt, "login remote")  # type: ignore[arg-type]
        assert res is not None and res.kind == "text" and "Logged in" in res.body
        mock_login.assert_awaited_once()

    res_missing = await cmd_mcp(rt, "login unknown")  # type: ignore[arg-type]
    assert res_missing is not None and res_missing.kind == "error"

    storage = FileTokenStorage("remote", path=auth_path)
    await storage.set_tokens(OAuthToken(access_token="abc", token_type="Bearer"))
    assert has_mcp_tokens("remote", path=auth_path)

    res_out = await cmd_mcp(rt, "logout remote")  # type: ignore[arg-type]
    assert res_out is not None and res_out.kind == "text" and "Logged out" in res_out.body
    assert not has_mcp_tokens("remote", path=auth_path)


def test_importing_oauth_and_controller_does_not_eagerly_import_mcp_sdk() -> None:
    import subprocess
    import sys

    code = (
        "import sys, quartz.mcp.oauth, quartz.core.controller; "
        "assert 'mcp.client.auth' not in sys.modules, 'mcp.client.auth imported eagerly'; "
        "assert 'mcp.shared.auth' not in sys.modules, 'mcp.shared.auth imported eagerly'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
