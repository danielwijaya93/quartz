"""MCP failure modes: connect/close timeouts and OAuth reliability.

Merged from `test_mcp_close_timeout.py`, `test_mcp_connect_timeout.py`, `test_mcp_oauth_reliability.py`.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import stat
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from quartz.asyncbridge import get_kernel_bridge
from quartz.core.commands.mcp_cmds import cmd_mcp
from quartz.kernel.client import KernelClient
from quartz.mcp.client import MCPManager, _build_retry_transport
from quartz.mcp.config import (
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

# --- from test_mcp_close_timeout.py ---


class _HangingStack:
    async def aclose(self) -> None:
        await asyncio.Future()


@pytest.mark.asyncio
async def test_mcp_manager_close_bounds_hanging_stack(tmp_path: Path) -> None:
    mgr = MCPManager(tmp_path)
    mgr._stacks["hanging"] = _HangingStack()  # type: ignore[assignment]
    mgr._sessions["hanging"] = object()  # type: ignore[assignment]

    await asyncio.wait_for(mgr.close(timeout=0.05), timeout=1.0)
    assert mgr._stacks == {}
    assert mgr._sessions == {}


def test_kernel_client_close_closes_mcp_on_io_loop(tmp_path: Path) -> None:
    io_loop = get_kernel_bridge().loop
    observed_loops: list[asyncio.AbstractEventLoop] = []

    class _FakeMCP:
        async def close(self) -> None:
            observed_loops.append(asyncio.get_running_loop())

    client = KernelClient(cwd=tmp_path)
    client._io_loop = io_loop
    client._host_rpc._host_mcp = _FakeMCP()  # type: ignore[assignment]

    client.close()
    assert observed_loops == [io_loop]


# --- from test_mcp_connect_timeout.py ---


@pytest.mark.asyncio
async def test_mcp_connect_session_times_out_on_hung_initialize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = {"stdio": False, "session": False}

    @contextlib.asynccontextmanager
    async def fake_stdio_client(params: Any, errlog: Any = None):
        del params, errlog
        try:
            yield object(), object()
        finally:
            closed["stdio"] = True

    class HangingClientSession:
        def __init__(self, read_stream: Any, write_stream: Any, **_kwargs: Any) -> None:
            del read_stream, write_stream

        async def __aenter__(self) -> HangingClientSession:
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            del exc_type, exc, tb
            closed["session"] = True

        async def initialize(self) -> None:
            await asyncio.sleep(60)

    fake_mcp = types.ModuleType("mcp")
    fake_mcp.ClientSession = HangingClientSession  # type: ignore[attr-defined]
    fake_mcp_client = types.ModuleType("mcp.client")
    fake_mcp_stdio = types.ModuleType("mcp.client.stdio")
    fake_mcp_stdio.StdioServerParameters = lambda **kw: kw  # type: ignore[attr-defined]
    fake_mcp_stdio.stdio_client = fake_stdio_client  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "mcp", fake_mcp)
    monkeypatch.setitem(sys.modules, "mcp.client", fake_mcp_client)
    monkeypatch.setitem(sys.modules, "mcp.client.stdio", fake_mcp_stdio)

    mgr = MCPManager(cwd=tmp_path)
    monkeypatch.setattr(
        mgr,
        "_servers",
        lambda: {"slow": {"command": "fake-bin", "args": [], "connect_timeout": 0.05}},
    )

    with pytest.raises(TimeoutError, match=r"slow.*timed out"):
        await mgr._get_session("slow")

    assert closed["session"] is True
    assert closed["stdio"] is True
    assert "slow" not in mgr._sessions


@pytest.mark.asyncio
async def test_mcp_captures_stderr_on_timeout_and_closes_on_same_owner_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    enter_tasks: list[asyncio.Task[Any] | None] = []
    exit_tasks: list[asyncio.Task[Any] | None] = []

    @contextlib.asynccontextmanager
    async def fake_stdio_client(params: Any, errlog: Any = None):
        del params
        enter_tasks.append(asyncio.current_task())
        if errlog is not None:
            errlog.write("fatal: missing API key in MCP child\n")
            errlog.flush()
        try:
            yield object(), object()
        finally:
            exit_tasks.append(asyncio.current_task())

    class _OkSession:
        def __init__(self, read_stream: Any, write_stream: Any, **_kwargs: Any) -> None:
            del read_stream, write_stream

        async def __aenter__(self) -> _OkSession:
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            del exc_type, exc, tb

        async def initialize(self) -> None:
            return None

    class _SlowSession(_OkSession):
        async def initialize(self) -> None:
            await asyncio.sleep(60)

    fake_mcp = types.ModuleType("mcp")
    fake_mcp.ClientSession = _SlowSession  # type: ignore[attr-defined]
    fake_mcp_client = types.ModuleType("mcp.client")
    fake_mcp_stdio = types.ModuleType("mcp.client.stdio")
    fake_mcp_stdio.StdioServerParameters = lambda **kw: kw  # type: ignore[attr-defined]
    fake_mcp_stdio.stdio_client = fake_stdio_client  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "mcp", fake_mcp)
    monkeypatch.setitem(sys.modules, "mcp.client", fake_mcp_client)
    monkeypatch.setitem(sys.modules, "mcp.client.stdio", fake_mcp_stdio)

    mgr = MCPManager(cwd=tmp_path)
    monkeypatch.setattr(
        mgr,
        "_servers",
        lambda: {"diag": {"command": "fake-bin", "args": [], "connect_timeout": 0.05}},
    )

    with pytest.raises(TimeoutError, match=r"missing API key in MCP child"):
        await mgr._get_session("diag")

    # Now verify normal connect + close() from a DIFFERENT task still exits on the SAME owner task.
    enter_tasks.clear()
    exit_tasks.clear()
    fake_mcp.ClientSession = _OkSession  # type: ignore[attr-defined]
    await mgr._get_session("diag")
    closer_task = asyncio.create_task(mgr.close())
    await closer_task
    assert len(enter_tasks) == 1 and len(exit_tasks) == 1
    assert enter_tasks[0] is exit_tasks[0]
    assert enter_tasks[0] is not closer_task


# --- from test_mcp_oauth_reliability.py ---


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


@pytest.mark.asyncio
async def test_mcp_http_client_preserves_env_proxies_and_wraps_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.mcp.handle import _build_mcp_http_client

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:3128")
    monkeypatch.setenv("ALL_PROXY", "socks5h://127.0.0.1:1080")

    client = _build_mcp_http_client(max_retries=2, base_delay=0.0)
    try:
        patterns = {str(p.pattern) for p in client._mounts}
        assert {"http://", "https://", "all://"} <= patterns
        assert hasattr(client._transport, "_inner")
        for mount_transport in client._mounts.values():
            if mount_transport is not None:
                assert hasattr(mount_transport, "_inner")
    finally:
        await client.aclose()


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


def test_importing_oauth_does_not_eagerly_import_mcp_sdk() -> None:
    import subprocess
    import sys

    code = (
        "import sys, quartz.mcp.oauth; "
        "assert 'mcp.client.auth' not in sys.modules, 'mcp.client.auth imported eagerly'; "
        "assert 'mcp.shared.auth' not in sys.modules, 'mcp.shared.auth imported eagerly'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.asyncio
async def test_bounded_stderr_capture_keeps_tail_in_memory() -> None:
    import asyncio

    from quartz.mcp.handle import _BoundedStderrCapture, _read_stderr_tail

    cap = _BoundedStderrCapture(max_bytes=128)
    writer = await cap.start()
    try:
        for i in range(50):
            writer.write(f"line-{i:02d}-payload\n")
        writer.flush()
        await asyncio.sleep(0.02)
        tail = _read_stderr_tail(cap, max_bytes=128, max_lines=5)
        lines = tail.splitlines()
        assert len(lines) == 5
        assert lines[-1] == "line-49-payload"
        assert "line-00-payload" not in tail
        assert len(cap._buf) <= 128
    finally:
        cap.close()


@pytest.mark.asyncio
async def test_file_token_storage_ignores_mismatched_url(tmp_path: Path) -> None:
    auth_path = tmp_path / "mcp-auth.json"
    orig = FileTokenStorage("svc", url="https://old.example.com/mcp", path=auth_path)
    await orig.set_tokens(OAuthToken(access_token="old-tok", token_type="Bearer"))

    moved = FileTokenStorage("svc", url="https://new.example.com/mcp", path=auth_path)
    assert await moved.get_tokens() is None
    assert await orig.get_tokens() is not None


@pytest.mark.asyncio
async def test_retry_transport_handles_streaming_request_not_read() -> None:
    calls = 0

    class _FakeStream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"jsonrpc":"2.0"}'

    class _FakeInner(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            return httpx2.Response(503, request=request)

        async def aclose(self) -> None:
            return None

    transport = _build_retry_transport(max_retries=2, base_delay=0.0, inner=_FakeInner())
    req = httpx2.Request("POST", "https://example.com/mcp", stream=_FakeStream())
    resp = await transport.handle_async_request(req)
    assert resp.status_code == 503
    assert calls == 1


@pytest.mark.asyncio
async def test_retry_transport_large_post_checks_method_without_full_scan() -> None:
    calls = 0

    class _FakeInner(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx2.Response(503, request=request)
            return httpx2.Response(200, request=request, content=b"ok")

        async def aclose(self) -> None:
            return None

    transport = _build_retry_transport(max_retries=2, base_delay=0.0, inner=_FakeInner())
    # Large non-mutating POST containing literal "tools/call" deep in payload should still retry.
    safe_body = b'{"jsonrpc":"2.0","method":"tools/list","params":{"pad":"' + (b"x" * 200_000) + b'tools/call"}}'
    resp = await transport.handle_async_request(httpx2.Request("POST", "https://example.com/mcp", content=safe_body))
    assert resp.status_code == 200
    assert calls == 2

    # Large tools/call POST must not retry.
    calls = 0
    call_body = b'{"jsonrpc":"2.0","method":"tools/call","params":{"pad":"' + (b"x" * 200_000) + b'"}}'
    resp2 = await transport.handle_async_request(httpx2.Request("POST", "https://example.com/mcp", content=call_body))
    assert resp2.status_code == 503
    assert calls == 1

    # Explicit extension tag overrides body inspection.
    calls = 0
    tagged_req = httpx2.Request(
        "POST",
        "https://example.com/mcp",
        content=call_body,
        extensions={"quartz_retryable": True},
    )
    resp3 = await transport.handle_async_request(tagged_req)
    assert resp3.status_code == 200
    assert calls == 2


def test_mark_mcp_tool_cache_dirty_is_immediate_in_memory(tmp_path: Path) -> None:
    import json

    from quartz.mcp.config import mark_mcp_tool_cache_dirty

    cache_path = tmp_path / "mcp_cache.json"
    save_mcp_tool_cache(
        {
            "a": [{"name": "t1", "description": "", "args": []}],
            "b": [{"name": "t2", "description": "", "args": []}],
        },
        cache_path=cache_path,
    )
    assert "a" in load_mcp_tool_cache(cache_path=cache_path)

    gen = mark_mcp_tool_cache_dirty("a", cache_path=cache_path)
    # In-memory lookup drops 'a' immediately while disk file still has it.
    assert "a" not in load_mcp_tool_cache(cache_path=cache_path)
    assert "a" in json.loads(cache_path.read_text(encoding="utf-8"))

    # Off-loop persistence clears both disk entry and pending marker.
    invalidate_mcp_tool_cache("a", cache_path=cache_path, generation=gen)
    assert "a" not in json.loads(cache_path.read_text(encoding="utf-8"))
    assert "b" in load_mcp_tool_cache(cache_path=cache_path)


def test_mcp_manager_caches_servers_and_invalidates_on_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    cfg_path = tmp_path / "mcp.json"
    cfg_path.write_text(json.dumps({"mcpServers": {"one": {"url": "https://one.example/mcp"}}}), encoding="utf-8")
    monkeypatch.setenv("MCP_CONFIG", str(cfg_path))

    mgr = MCPManager(cwd=tmp_path)
    assert mgr.list_servers() == ["one"]

    calls = 0
    orig_loader = sys.modules["quartz.mcp.client"].load_mcp_servers

    def _counting_loader(cwd: Path | None = None) -> dict[str, dict[str, Any]]:
        nonlocal calls
        calls += 1
        return orig_loader(cwd)

    monkeypatch.setattr("quartz.mcp.client.load_mcp_servers", _counting_loader)
    assert mgr.list_servers() == ["one"]
    assert mgr.list_servers() == ["one"]
    assert calls == 0

    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "one": {"url": "https://one.example/mcp"},
                    "two": {"url": "https://two.example/mcp"},
                }
            }
        ),
        encoding="utf-8",
    )
    assert mgr.list_servers() == ["one", "two"]
    assert calls == 1
