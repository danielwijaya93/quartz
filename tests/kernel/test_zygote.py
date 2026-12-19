"""Unit tests for the Linux fork-zygote kernel worker."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

from quartz.kernel.client import KernelClient
from quartz.kernel.zygote import ZygoteClient, zygote_supported

pytestmark = pytest.mark.skipif(not zygote_supported(), reason="fork-zygote is Linux-only")


async def test_zygote_client_isolates_state_env_and_cwd(tmp_path: Path) -> None:
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()

    k_a = KernelClient(cwd=dir_a, prewarm=False)
    k_b = KernelClient(cwd=dir_b, prewarm=False)
    try:
        r1 = await k_a.exec_cell("import os; secret = 42; print(os.getpid(), os.getcwd())")
        r2 = await k_b.exec_cell("import os; print('secret' in globals(), os.getpid(), os.getcwd())")
        assert r1.ok, r1.stderr
        assert r2.ok, r2.stderr
        pid1, cwd1 = r1.stdout.strip().split(" ", 1)
        has_secret, pid2, cwd2 = r2.stdout.strip().split(" ", 2)
        assert has_secret == "False"
        assert pid1 != pid2
        assert Path(cwd1).resolve() == dir_a.resolve()
        assert Path(cwd2).resolve() == dir_b.resolve()
    finally:
        await k_a.aclose()
        await k_b.aclose()


async def test_zygote_propagates_env_and_kill_returncode(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("QUARTZ_ZYGOTE_TEST_VAR", "v1")
    kc = KernelClient(cwd=tmp_path, prewarm=False)
    try:
        r1 = await kc.exec_cell("import os; print(os.environ['QUARTZ_ZYGOTE_TEST_VAR'])")
        assert r1.ok and r1.stdout.strip() == "v1"

        monkeypatch.setenv("QUARTZ_ZYGOTE_TEST_VAR", "v2")
        r2 = await kc.exec_cell("import os; print(os.environ['QUARTZ_ZYGOTE_TEST_VAR'])")
        assert r2.ok and r2.stdout.strip() == "v2"

        # Timeout triggers SIGKILL on process group and returns cleanly.
        r3 = await kc.exec_cell("import time; time.sleep(5)", timeout=0.15)
        assert not r3.ok
        assert "timed out" in r3.stderr.lower()
    finally:
        await kc.aclose()


async def test_zygote_fallback_when_disabled(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("QUARTZ_NO_ZYGOTE", "1")
    assert not zygote_supported()
    kc = KernelClient(cwd=tmp_path, prewarm=False)
    try:
        res = await kc.exec_cell("print(21 * 2)")
        assert res.ok and res.stdout.strip() == "42"
    finally:
        await kc.aclose()


async def test_zygote_client_direct_spawn_and_close(tmp_path: Path) -> None:
    pkg_root = str(Path(__file__).resolve().parents[2] / "src")
    client = ZygoteClient(pkg_root=pkg_root)
    try:
        env = os.environ.copy()
        env["PYTHONPATH"] = pkg_root
        proc = await client.spawn(cwd=str(tmp_path), env=env, limit=1024 * 1024)
        proc.kill()
        rc = await asyncio.wait_for(proc.wait(), timeout=2.0)
        assert rc != 0
    finally:
        client.close()


async def test_zygote_marks_unavailable_and_falls_back_when_af_unix_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno
    import socket

    import quartz.kernel.zygote as zygote_mod

    pkg_root = str(Path(__file__).resolve().parents[2] / "src")
    calls = 0

    def _blocked_socketpair(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(socket, "socketpair", _blocked_socketpair)
    fresh_zygote = ZygoteClient(pkg_root=pkg_root)
    monkeypatch.setattr("quartz.kernel.client.get_shared_zygote", lambda _root: fresh_zygote)
    assert zygote_mod.zygote_supported()

    kc = KernelClient(cwd=tmp_path, prewarm=False)
    try:
        r1 = await kc.exec_cell("print('cell1')")
        r2 = await kc.exec_cell("print('cell2')")
        assert r1.ok and r1.stdout.strip() == "cell1"
        assert r2.ok and r2.stdout.strip() == "cell2"
        assert fresh_zygote.unavailable is True
        # Circuit breaker trips on the very first EPERM without retrying on subsequent cells.
        assert calls == 1
    finally:
        await kc.aclose()
        fresh_zygote.close()
