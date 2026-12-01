"""Tests for bounded MCP connect/initialize timeouts."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from quartz.mcp.client import MCPManager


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
