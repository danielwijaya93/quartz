"""MCP client: connection, tool listing, ranked search, shared pool, host proxy.

Merged from `test_mcp.py`, `test_mcp_ranked_search.py`, `test_pool.py`, `test_host_proxy.py`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from quartz.cli.subcommands import _handle_mcp_cli
from quartz.core.prompt import build_system_prompt
from quartz.kernel.client import KernelClient
from quartz.mcp.client import HostMCPProxy, MCPManager
from quartz.mcp.config import add_mcp_server, load_mcp_servers, remove_mcp_server
from quartz.mcp.pool import SharedHostMCPPool

# --- from test_mcp.py ---
DEMO_MCP_SERVER = '''
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("demo")

@mcp.tool()
def add(a: int, b: int) -> int:
    """Add two integers together."""
    return a + b

@mcp.tool()
def greet(name: str) -> dict:
    """Return a structured greeting payload."""
    return {"greeting": f"hello, {name}"}

if __name__ == "__main__":
    mcp.run(transport="stdio")
'''


def _setup_demo_mcp(tmp_path: Path) -> Path:
    server_script = tmp_path / "demo_mcp_server.py"
    server_script.write_text(DEMO_MCP_SERVER, encoding="utf-8")
    mcp_cfg = {
        "mcpServers": {
            "demo": {
                "command": sys.executable,
                "args": [str(server_script)],
            }
        }
    }
    cfg_path = tmp_path / "mcp.json"
    cfg_path.write_text(json.dumps(mcp_cfg), encoding="utf-8")
    return cfg_path


async def test_mcp_in_kernel_and_prompt(tmp_path: Path, monkeypatch) -> None:
    cfg_path = _setup_demo_mcp(tmp_path)
    monkeypatch.setenv("MCP_CONFIG", str(cfg_path))

    prompt = build_system_prompt(tmp_path)
    assert "## MCP Servers" in prompt
    assert "1 configured" in prompt
    assert "`demo`" in prompt
    assert "mcp.list_tools(server)" in prompt
    assert "await mcp.call_tool" in prompt
    assert "await gather(...)" in prompt

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r1 = await kernel.exec_cell("mcp.list_servers()")
        assert r1.ok
        assert r1.result == "['demo']"

        r2 = await kernel.exec_cell("tools = await mcp.search_tools('add')\n[t['name'] for t in tools]")
        assert r2.ok
        assert r2.result == "['add']"

        r3 = await kernel.exec_cell("await mcp.call_tool('demo', 'add', {'a': 19, 'b': 23})")
        assert r3.ok
        assert r3.result == "'42'" or r3.result == "42"

        r4 = await kernel.exec_cell("await mcp.call_tool('demo', 'greet', {'name': 'world'})")
        assert r4.ok
        assert "hello, world" in (r4.result or "")
    finally:
        kernel.close()


def test_mcp_cli_add_list_remove_and_disabled(tmp_path: Path, monkeypatch) -> None:
    cfg_path = tmp_path / "mcp.json"
    monkeypatch.setenv("MCP_CONFIG", str(cfg_path))

    _handle_mcp_cli(["add", "http_srv", "--url", "https://example.com/mcp", "--header", "Authorization=Bearer tok"])
    _handle_mcp_cli(["add", "stdio_srv", "--env", "FOO=bar", "--", "npx", "-y", "demo-pkg"])
    _handle_mcp_cli(["add", "off_srv", "--url", "https://off.example/mcp", "--disabled"])

    enabled = load_mcp_servers()
    assert set(enabled.keys()) == {"http_srv", "stdio_srv"}
    assert enabled["http_srv"]["headers"] == {"Authorization": "Bearer tok"}
    assert enabled["stdio_srv"] == {"command": "npx", "args": ["-y", "demo-pkg"], "env": {"FOO": "bar"}}

    _handle_mcp_cli(["disable", "--all"])
    assert load_mcp_servers() == {}

    _handle_mcp_cli(["enable", "http_srv"])
    assert set(load_mcp_servers().keys()) == {"http_srv"}

    assert remove_mcp_server("http_srv", cfg_path) is True
    assert remove_mcp_server("missing", cfg_path) is False
    assert set(load_mcp_servers().keys()) == set()


def test_add_mcp_server_writes_0600_mode(tmp_path: Path) -> None:
    import stat

    cfg_path = add_mcp_server(
        "sec",
        {"url": "https://example.com/mcp", "x-api-key": "secret"},
        config_path=tmp_path / "mcp.json",
    )
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600


def test_mcp_http_auth_uses_read_timeout_300(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    from contextlib import asynccontextmanager

    import httpx2
    import mcp
    import mcp.client.streamable_http as streamable_http

    from quartz.mcp.client import MCPManager

    captured: dict[str, object] = {}

    @asynccontextmanager
    async def fake_async_client(*, headers=None, timeout=None, **kwargs):
        captured["headers"] = headers
        captured["timeout"] = timeout
        yield object()

    @asynccontextmanager
    async def fake_streamable_http_client(url, http_client=None, **kwargs):
        captured["url"] = url
        captured["http_client"] = http_client
        yield ("r", "w", None)

    class FakeSession:
        def __init__(self, r, w) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def initialize(self) -> None:
            captured["initialized"] = True

    monkeypatch.setattr(httpx2, "AsyncClient", fake_async_client)
    monkeypatch.setattr(streamable_http, "streamable_http_client", fake_streamable_http_client)
    monkeypatch.setattr(mcp, "ClientSession", FakeSession)

    cfg = tmp_path / "mcp.json"
    add_mcp_server("auth_http", {"url": "https://example.com/mcp", "x-api-key": "tok"}, config_path=cfg)
    monkeypatch.setenv("MCP_CONFIG", str(cfg))

    async def _run() -> None:
        mgr = MCPManager(cwd=tmp_path)
        try:
            await mgr._connect_session("auth_http")
        finally:
            await mgr.close()

    asyncio.run(_run())
    assert captured["headers"] == {"x-api-key": "tok"}
    timeout = captured["timeout"]
    assert isinstance(timeout, httpx2.Timeout)
    assert timeout.read == 300.0
    assert captured["initialized"] is True


def _write_cfg(path: Path, servers: dict) -> None:
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def test_project_mcp_config_merges_over_global(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))

    global_cfg = tmp_path / "global.json"
    _write_cfg(global_cfg, {"a": {"command": "ga"}, "b": {"command": "gb"}, "c": {"command": "gc"}})
    monkeypatch.setenv("MCP_CONFIG", str(global_cfg))
    project = tmp_path / "proj"
    _write_cfg(
        project / ".quartz" / "mcp.json",
        {"a": {"command": "pa"}, "b": {"enabled": False, "command": "gb"}, "d": {"url": "http://x"}},
    )

    # Project config always loads: 'd' is added, 'a' overrides global, 'b' is disabled.
    servers = load_mcp_servers(project)
    assert servers["a"]["command"] == "pa"
    assert "b" not in servers
    assert set(servers) == {"a", "c", "d"}
    assert set(load_mcp_servers()) == {"a", "b", "c"}
    assert set(load_mcp_servers(tmp_path / "empty")) == {"a", "b", "c"}


def test_save_mcp_tool_cache_is_atomic_and_private(tmp_path: Path) -> None:
    import stat

    from quartz.mcp.config import load_mcp_tool_cache, save_mcp_tool_cache

    cache = tmp_path / "sub" / "cache.json"
    save_mcp_tool_cache({"s": [{"name": "t", "args": []}]}, cache)
    save_mcp_tool_cache({"s2": []}, cache)
    assert set(load_mcp_tool_cache(cache)) == {"s", "s2"}
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    assert [p.name for p in cache.parent.iterdir() if not p.name.endswith(".lock")] == ["cache.json"]


class _FakeSession:
    def __init__(self, exc: BaseException | None = None, delay: float = 0.0) -> None:
        self.exc, self.delay = exc, delay

    async def call_tool(self, tool: str, args: dict):
        import asyncio
        from types import SimpleNamespace

        await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return SimpleNamespace(isError=False, structuredContent={"ok": tool}, content=[])


def _manager_with(session: _FakeSession, tmp_path: Path, timeout: float | None = None):
    from quartz.mcp.client import MCPManager

    mgr = MCPManager(cwd=tmp_path)
    spec: dict = {"command": "x"}
    if timeout is not None:
        spec["timeout"] = timeout
    mgr._servers = lambda: {"s": spec}  # type: ignore[method-assign]
    mgr._sessions["s"] = session
    return mgr


def test_call_tool_keeps_session_on_application_error(tmp_path: Path) -> None:
    import asyncio

    import pytest
    from mcp.shared.exceptions import MCPError

    session = _FakeSession(exc=MCPError(-32602, "bad args"))
    mgr = _manager_with(session, tmp_path)
    with pytest.raises(MCPError):
        asyncio.run(mgr.call_tool("s", "t", {}))
    assert mgr._sessions.get("s") is session

    session.exc = MCPError(-32000, "closed")
    with pytest.raises(MCPError):
        asyncio.run(mgr.call_tool("s", "t", {}))
    assert "s" not in mgr._sessions

    mgr._sessions["s"] = session
    session.exc = OSError("boom")
    with pytest.raises(OSError):
        asyncio.run(mgr.call_tool("s", "t", {}))
    assert "s" not in mgr._sessions


def test_call_tool_timeout_drops_session(tmp_path: Path) -> None:
    import asyncio

    import pytest

    mgr = _manager_with(_FakeSession(delay=5), tmp_path, timeout=0.05)
    with pytest.raises(TimeoutError, match="timed out"):
        asyncio.run(mgr.call_tool("s", "slow", {}))
    assert "s" not in mgr._sessions

    ok = _manager_with(_FakeSession(), tmp_path, timeout=5)
    assert asyncio.run(ok.call_tool("s", "fast", {})) == {"ok": "fast"}
    assert ok._call_timeout("s") == 5.0
    assert ok._call_timeout("missing") == 60.0


def test_search_tools_uses_cache_without_connecting(tmp_path: Path, monkeypatch) -> None:
    import asyncio

    from quartz.mcp.client import MCPManager
    from quartz.mcp.config import save_mcp_tool_cache

    cache_path = tmp_path / "mcp_cache.json"
    monkeypatch.setattr("quartz.mcp.config.default_mcp_cache_path", lambda: cache_path)
    save_mcp_tool_cache(
        {
            "cached_srv": [
                {"name": "fetch_invoice", "description": "Download PDF invoice", "args": ["invoice_id"]},
                {"name": "ping", "description": "Health check", "args": []},
            ]
        },
        cache_path,
    )

    mgr = MCPManager(cwd=tmp_path)
    mgr._servers = lambda: {"cached_srv": {"command": "nonexistent"}}  # type: ignore[method-assign]

    async def _fail_connect(server: str):
        raise AssertionError(f"Should not connect to cached server {server}")

    mgr._get_session = _fail_connect  # type: ignore[method-assign]

    hits = asyncio.run(mgr.search_tools("invoice"))
    assert len(hits) == 1
    assert hits[0]["server"] == "cached_srv"
    assert hits[0]["name"] == "fetch_invoice"

    # limit= slices results instead of raising TypeError
    limited = asyncio.run(mgr.search_tools("", limit=1))
    assert len(limited) == 1


def test_mcp_manager_list_tools_refresh_and_proxy_dict_arg(tmp_path: Path) -> None:
    import asyncio
    from types import SimpleNamespace

    from quartz.mcp.client import _MCPToolProxy

    class _ListSession(_FakeSession):
        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name="t1", description="d", inputSchema={})])

    mgr = _manager_with(_ListSession(), tmp_path)
    listed = asyncio.run(mgr.list_tools("s", refresh=True))
    assert len(listed) == 1 and listed[0]["name"] == "t1"

    seen: list[dict] = []

    async def _fake_call(server: str, tool: str, arguments: dict | None = None, **_kw):
        seen.append(dict(arguments or {}))
        return "ok"

    mgr.call_tool = _fake_call  # type: ignore[method-assign]
    proxy = _MCPToolProxy(mgr, "s", "t1")
    assert asyncio.run(proxy({"a": 1})) == "ok"
    assert asyncio.run(proxy({"a": 1}, b=2)) == "ok"
    assert seen == [{"a": 1}, {"a": 1, "b": 2}]


# --- from test_mcp_ranked_search.py ---


@pytest.mark.asyncio
async def test_search_tools_ranks_partial_multi_word_queries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = MCPManager(tmp_path)
    monkeypatch.setattr(mgr, "list_servers", lambda: ["obscura", "exa"])
    fake_cache: dict[str, list[dict[str, Any]]] = {
        "obscura": [
            {"name": "browser_navigate", "description": "Navigate to a URL", "args": ["url"]},
            {"name": "browser_tab_new", "description": "Open a new tab", "args": []},
            {"name": "browser_click", "description": "Click an element", "args": ["selector"]},
        ],
        "exa": [
            {"name": "web_search_exa", "description": "Search the web", "args": ["query"]},
        ],
    }
    monkeypatch.setattr("quartz.mcp.client.load_mcp_tool_cache", lambda: fake_cache)

    # Multi-word query where no single tool contains all 3 words
    results = await mgr.search_tools("browser open navigate", limit=5)
    names = [r["name"] for r in results]
    assert "browser_navigate" in names
    assert "browser_tab_new" in names
    # browser_navigate matches 'browser' + 'navigate' in name (higher score than click)
    assert names.index("browser_navigate") < names.index("browser_click")
    assert "web_search_exa" not in names


@pytest.mark.asyncio
async def test_search_tools_returns_empty_when_no_terms_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = MCPManager(tmp_path)
    monkeypatch.setattr(mgr, "list_servers", lambda: ["exa"])
    monkeypatch.setattr(
        "quartz.mcp.client.load_mcp_tool_cache",
        lambda: {"exa": [{"name": "web_search_exa", "description": "Search", "args": ["query"]}]},
    )

    assert await mgr.search_tools("nonexistent_xyz") == []


# --- from test_pool.py ---


def test_shared_mcp_pool_shares_global_manager_across_folders_and_isolates_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    dir_a = tmp_path / "proj_a"
    dir_b = tmp_path / "proj_b"
    dir_custom = tmp_path / "proj_custom"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_custom / ".quartz").mkdir(parents=True)
    (dir_custom / ".quartz" / "mcp.json").write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")

    pool = SharedHostMCPPool()
    try:
        m_a = pool.get_manager(dir_a)
        m_b = pool.get_manager(dir_b)
        # Neither folder has a .quartz/mcp.json -> same global MCPManager!
        assert m_a is m_b
        assert pool.manager_count() == 1

        # proj_custom defines a project config, so it gets its own cached manager
        # reused across sessions there.
        m_custom1 = pool.get_manager(dir_custom)
        m_custom2 = pool.get_manager(dir_custom)
        assert m_custom1 is not m_a
        assert m_custom1 is m_custom2
        assert pool.manager_count() == 2

        loop1 = pool.ensure_loop()
        loop2 = pool.ensure_loop()
        assert loop1 is loop2
        assert loop1.is_running()
    finally:
        pool.close()
        assert pool.manager_count() == 0


def _wait_closed(mgr: Any, timeout: float = 2.0) -> None:
    import time

    deadline = time.monotonic() + timeout
    while mgr.closed < 1:
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for stale MCPManager.close()")
        time.sleep(0.01)


def test_shared_mcp_pool_reloads_on_global_config_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import quartz.mcp.client as mcp_client

    created: list[Any] = []

    class _FakeMCPManager:
        def __init__(self, cwd: Path | None = None, *, on_image: Any = None) -> None:
            self.cwd = cwd
            self.on_image = on_image
            self.closed = 0
            created.append(self)

        async def close(self) -> None:
            self.closed += 1

    monkeypatch.setattr(mcp_client, "MCPManager", _FakeMCPManager)
    global_cfg = tmp_path / "mcp.json"
    _write_cfg(global_cfg, {"alpha": {"command": "echo"}})
    monkeypatch.setenv("MCP_CONFIG", str(global_cfg))

    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    pool = SharedHostMCPPool()
    try:
        m1 = pool.get_manager(dir_a)
        m1_again = pool.get_manager(dir_b)
        assert m1 is m1_again
        assert pool.manager_count() == 1
        assert m1.closed == 0

        # Rewrite global config with changed size & mtime.
        _write_cfg(global_cfg, {"alpha": {"command": "echo"}, "beta": {"url": "https://example.com/mcp"}})
        m2 = pool.get_manager(dir_a)
        assert m2 is not m1
        assert pool.manager_count() == 1
        assert m1.closed == 1
        assert m2.closed == 0
    finally:
        pool.close()
        assert pool.manager_count() == 0


def test_shared_mcp_pool_reloads_on_project_config_lifecycle_with_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import quartz.mcp.client as mcp_client

    class _FakeMCPManager:
        def __init__(self, cwd: Path | None = None, *, on_image: Any = None) -> None:
            self.cwd = cwd
            self.on_image = on_image
            self.closed = 0

        async def close(self) -> None:
            self.closed += 1

    monkeypatch.setattr(mcp_client, "MCPManager", _FakeMCPManager)
    global_cfg = tmp_path / "global_mcp.json"
    _write_cfg(global_cfg, {"global_srv": {"command": "echo"}})
    monkeypatch.setenv("MCP_CONFIG", str(global_cfg))

    dir_p = tmp_path / "proj"
    dir_p.mkdir()
    proj_cfg = dir_p / ".quartz" / "mcp.json"

    pool = SharedHostMCPPool()
    try:
        pool.ensure_loop()
        m_global = pool.get_manager(dir_p)
        assert pool.manager_count() == 1

        # Project .quartz/mcp.json appears -> new scoped manager, global stays alive.
        _write_cfg(proj_cfg, {"proj_srv": {"command": "echo"}})
        m_proj1 = pool.get_manager(dir_p)
        assert m_proj1 is not m_global
        assert m_proj1.cwd == dir_p.resolve()
        assert pool.manager_count() == 2
        assert m_global.closed == 0

        # Project .quartz/mcp.json modified -> scoped manager replaced, old closed on bridge loop.
        _write_cfg(proj_cfg, {"proj_srv": {"command": "echo", "args": ["--v2"]}})
        m_proj2 = pool.get_manager(dir_p)
        assert m_proj2 is not m_proj1
        assert pool.manager_count() == 2
        _wait_closed(m_proj1)
        assert m_proj1.closed == 1

        # Global mcp.json modified -> scoped manager is also invalidated on next fetch.
        _write_cfg(global_cfg, {"global_srv": {"command": "echo"}, "extra": {"url": "https://example.com"}})
        m_proj3 = pool.get_manager(dir_p)
        assert m_proj3 is not m_proj2
        _wait_closed(m_proj2)
        assert m_proj2.closed == 1

        # Project .quartz/mcp.json disappears -> falls back to global, evicts & closes stale project manager.
        proj_cfg.unlink()
        m_after = pool.get_manager(dir_p)
        assert m_after is not m_proj3
        assert m_after is not m_global  # global also changed above
        assert m_after.cwd is None
        assert pool.manager_count() == 1
        _wait_closed(m_proj3)
        _wait_closed(m_global)
        assert m_proj3.closed == 1
        assert m_global.closed == 1
    finally:
        pool.close()
        assert pool.manager_count() == 0


@pytest.mark.asyncio
async def test_shared_mcp_pool_reloads_inside_running_async_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    import quartz.mcp.client as mcp_client

    class _FakeMCPManager:
        def __init__(self, cwd: Path | None = None, *, on_image: Any = None) -> None:
            self.cwd = cwd
            self.closed = 0

        async def close(self) -> None:
            self.closed += 1

    monkeypatch.setattr(mcp_client, "MCPManager", _FakeMCPManager)
    global_cfg = tmp_path / "async_mcp.json"
    _write_cfg(global_cfg, {"a": {"command": "echo"}})
    monkeypatch.setenv("MCP_CONFIG", str(global_cfg))

    pool = SharedHostMCPPool()
    try:
        m1 = pool.get_manager(tmp_path)
        _write_cfg(global_cfg, {"a": {"command": "echo"}, "b": {"command": "true"}})
        m2 = pool.get_manager(tmp_path)
        assert m2 is not m1
        for _ in range(20):
            if m1.closed == 1:
                break
            await asyncio.sleep(0.01)
        assert m1.closed == 1
    finally:
        await pool.aclose()
        assert pool.manager_count() == 0


# --- from test_host_proxy.py ---


@pytest.mark.asyncio
async def test_host_mcp_proxy_methods_and_images() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    images: list[dict[str, str]] = []

    async def fake_rpc(method: str, params: dict[str, Any], timeout: float | None) -> dict[str, Any]:
        calls.append((method, params))
        if method == "mcp.list_tools":
            return {"ok": True, "result": [{"server": "demo", "name": "ping", "args": ["x"]}], "servers": ["demo"]}
        if method == "mcp.search_tools":
            return {"ok": True, "result": [{"server": "demo", "name": "ping"}], "servers": ["demo"]}
        if method == "mcp.call_tool":
            return {
                "ok": True,
                "result": f"pong:{params['arguments'].get('x')}",
                "servers": ["demo"],
                "images": [{"mimeType": "image/png", "data": "AAAA"}],
            }
        raise AssertionError(f"Unexpected method {method}")

    proxy = HostMCPProxy(fake_rpc, initial_servers=["alpha"], on_image=images.append)
    assert proxy.list_servers() == ["alpha"]

    tools = await proxy.list_tools("demo")
    assert tools == [{"server": "demo", "name": "ping", "args": ["x"]}]
    assert proxy.list_servers() == ["demo"]

    found = await proxy.search_tools("ping", limit=5)
    assert found == [{"server": "demo", "name": "ping"}]

    res1 = await proxy.demo.ping(x=42)
    assert res1 == "pong:42"
    assert len(images) == 1
    assert images[0]["data"] == "AAAA"

    res2 = await proxy["demo"]["ping"](x=99)
    assert res2 == "pong:99"
    assert len(images) == 2

    await proxy.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_type", "expected_exc"),
    [
        ("KeyError", KeyError),
        ("TimeoutError", TimeoutError),
        ("ValueError", ValueError),
        ("RuntimeError", RuntimeError),
    ],
)
async def test_host_mcp_proxy_error_mapping(error_type: str, expected_exc: type[Exception]) -> None:
    async def failing_rpc(_method: str, _params: dict[str, Any], _timeout: float | None) -> dict[str, Any]:
        return {"ok": False, "error_type": error_type, "error": "boom"}

    proxy = HostMCPProxy(failing_rpc)
    with pytest.raises(expected_exc, match="boom"):
        await proxy.call_tool("missing", "tool")


async def test_kernel_client_host_mcp_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mcp_cfg = tmp_path / "mcp.json"
    mcp_cfg.write_text(
        json.dumps({"mcpServers": {"echo": {"command": "echo", "args": ["hi"]}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("MCP_CONFIG", str(mcp_cfg))

    kc = KernelClient(cwd=tmp_path, host_mcp=True)
    kc.start(timeout=10.0)
    try:
        # Replace host MCPManager methods with deterministic async stubs to verify full JSONL RPC
        mgr = kc._get_host_mcp()

        async def stub_list_tools(server: str | None = None, *, refresh: bool = False) -> list[dict[str, Any]]:
            return [{"server": "echo", "name": "say", "description": "say hi", "args": ["msg"]}]

        async def stub_call_tool(server: str, tool: str, arguments: dict[str, Any] | None = None) -> Any:
            from quartz.kernel.client import _HOST_IMAGE_SINK

            sink = _HOST_IMAGE_SINK.get()
            if sink is not None:
                sink.append({"mimeType": "image/png", "data": "iVBORw0KGgo="})
            return {"server": server, "tool": tool, "msg": (arguments or {}).get("msg")}

        monkeypatch.setattr(mgr, "list_tools", stub_list_tools)
        monkeypatch.setattr(mgr, "call_tool", stub_call_tool)

        res = await kc.exec_cell(
            "servers = mcp.list_servers()\n"
            "tools = await mcp.list_tools('echo')\n"
            "out = await mcp.echo.say(msg='hello')\n"
            "print(type(mcp.impl).__name__, servers, len(tools), out['msg'])"
        )
        assert res.ok, res.stderr
        assert "HostMCPProxy ['echo'] 1 hello" in res.stdout
        assert len(res.images) == 1
        assert res.images[0]["data"] == "iVBORw0KGgo="
    finally:
        kc.close()
