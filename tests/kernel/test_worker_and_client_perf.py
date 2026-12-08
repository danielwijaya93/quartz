"""Kernel worker launch, action classification, event wake, and shared MCP pool tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from quartz.kernel.actions import _describe_shell_command
from quartz.kernel.client import KernelClient
from quartz.mcp.pool import close_shared_host_mcp_pool, get_shared_host_mcp_pool


def test_launch_worker_uses_python_module_instead_of_uv_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.kernel.worker import KernelWorker

    # The shim path is chosen by the bridge env; pin it off so the assertion
    # describes the plain launch rather than whatever shell ran the tests.
    monkeypatch.delenv("QUARTZ_HOST_BRIDGE_SOCK", raising=False)
    captured: list[str] = []

    worker = KernelWorker.__new__(KernelWorker)
    worker.headless = False

    def _fake_start_bash(cmd: str, timeout: float | None = None) -> Any:
        captured.append(cmd)
        return "handle"

    worker._start_bash = _fake_start_bash  # type: ignore[method-assign]
    out = worker._launch_worker(str(tmp_path / "p.md"), str(tmp_path), "sess-123")
    assert out == "handle"
    assert len(captured) == 1
    cmd = captured[0]
    assert "uv run" not in cmd
    assert "-m quartz -p" in cmd
    assert "sess-123" in cmd


def test_action_classifier_recognizes_python_m_quartz() -> None:
    label = _describe_shell_command(
        '/opt/venv/bin/python -m quartz -p "$(cat prompt.md)" -r abc --fork --cwd /repo/wt'
    )
    assert label == "Quartz worker · wt"


async def test_kernel_client_wait_until_event_wakes_immediately_on_wake_event_waiters() -> None:
    kc = KernelClient(cwd=Path.cwd())
    task = asyncio.create_task(kc.wait_event(timeout=None))
    await asyncio.sleep(0.02)
    assert not task.done()

    kc.wake_event_waiters()
    # wait_for's 1.0s bound is the timing assertion: without the wake the task never finishes.
    res = await asyncio.wait_for(task, timeout=1.0)
    assert res is False


def test_kernel_client_shared_host_mcp_keeps_pool_alive_after_close(tmp_path: Path) -> None:
    close_shared_host_mcp_pool()
    try:
        kc1 = KernelClient(cwd=tmp_path, shared_host_mcp=True)
        kc2 = KernelClient(cwd=tmp_path, shared_host_mcp=True)

        mgr1 = kc1._get_host_mcp()
        mgr2 = kc2._get_host_mcp()
        assert mgr1 is mgr2

        loop1 = kc1._ensure_host_loop()
        loop2 = kc2._ensure_host_loop()
        assert loop1 is loop2

        # Closing kc1 must NOT stop the shared loop or evict the shared manager.
        kc1.close()
        assert loop1.is_running()
        assert get_shared_host_mcp_pool().manager_count() == 1

        kc2.close()
    finally:
        close_shared_host_mcp_pool()


async def test_prewarm_reuses_fresh_worker_preserves_isolation_and_reaps_on_close(
    tmp_path: Path, monkeypatch: Any
) -> None:
    kernel = KernelClient(cwd=tmp_path, prewarm=True, warm_idle_ttl=0.15)
    await kernel.astart()
    try:
        # Wait briefly for background pre-warm to spawn one untouched spare worker.
        for _ in range(40):
            if kernel._warm_pool.has_warm_worker:
                break
            await asyncio.sleep(0.01)
        assert kernel._warm_pool.has_warm_worker
        warm_pid = kernel._warm_pool.warm_pid

        # First cell consumes the pre-warmed worker and isolates its state.
        r1 = await kernel.exec_cell("import os; x = 99; print(os.getpid())")
        assert r1.ok, r1.stderr
        assert int(r1.stdout.strip()) == warm_pid

        # Changing host env invalidates any stale spare worker so new env is seen.
        monkeypatch.setenv("QUARTZ_PREWARM_ENV_CHECK", "fresh-val")
        r2 = await kernel.exec_cell("import os; print('x' in globals(), os.getenv('QUARTZ_PREWARM_ENV_CHECK'))")
        assert r2.ok, r2.stderr
        assert r2.stdout.strip() == "False fresh-val"

        # Idle TTL automatically reaps the spare worker.
        await asyncio.sleep(0.25)
        assert not kernel._warm_pool.has_warm_worker
    finally:
        await kernel.aclose()
        assert not kernel._warm_pool.has_warm_worker
