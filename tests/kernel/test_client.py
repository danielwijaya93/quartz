"""Kernel client and worker: protocol, stateless exec, history, launch, in-process mode.

Merged from `test_async_client.py`, `test_async_kernel.py`, `test_kernel_protocol.py`, `test_inprocess_kernel.py`, `test_stateless_kernel.py`, `test_history.py`, `test_worker_launch.py`, `test_worker_and_client_perf.py`.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import sys
import threading
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from quartz.asyncbridge import get_kernel_bridge
from quartz.core.session import Session
from quartz.core.session_index import get_session_index
from quartz.kernel.base import CellExecutor, Kernel, KernelIntrospector
from quartz.kernel.client import KernelClient
from quartz.kernel.fake import FakeKernel
from quartz.kernel.history import list_sessions, read_session, search_history
from quartz.kernel.host_bash import HostBashManager, is_worker_command
from quartz.kernel.host_rpc import HostRpcHandler
from quartz.kernel.intent import _describe_shell_command
from quartz.mcp.pool import close_shared_host_mcp_pool, get_shared_host_mcp_pool

# --- from test_async_client.py ---

class TestAsyncKernelClientNativeTransport:
    async def test_astart_on_bound_loop_spawns_zero_os_threads(self, tmp_path: Path) -> None:
        client = KernelClient(cwd=tmp_path)
        before_threads = {t.ident for t in threading.enumerate()}
        try:
            await client.astart()
            new_threads = [t for t in threading.enumerate() if t.ident not in before_threads]
            # Zero per-kernel Quartz reader/stderr/host-loop threads are spawned
            assert not any(t.name.startswith("quartz-") for t in new_threads)
            assert not hasattr(client, "_reader_thread")
            assert not hasattr(client, "_stderr_thread")
            assert not client._active_procs

            res = await client.exec_cell("val = 6 * 7; val")
            assert res.ok is True
            assert res.result == "42"
            assert not client._active_procs
        finally:
            await client.aclose()
            # Idempotent second close
            await client.aclose()

    async def test_large_jsonl_output_exceeding_64kb_stream_limit(self, tmp_path: Path) -> None:
        # 120 KiB PNG payload encodes to ~160 KiB base64 in a single JSONL line (>64 KiB asyncio default)
        big_png = tmp_path / "big.png"
        big_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"A" * (120 * 1024))
        client = KernelClient(cwd=tmp_path)
        try:
            await client.astart()
            res = await client.exec_cell(f"view_image({str(big_png)!r})")
            assert res.ok is True
            assert len(res.images) == 1
            assert len(res.images[0]["data"]) > 150_000
        finally:
            await client.aclose()

    async def test_native_async_helpers_and_unknown_jobs(self, tmp_path: Path) -> None:
        c1 = KernelClient(cwd=tmp_path)
        try:
            await c1.astart()
            r1 = await c1.exec_cell("answer = 99; answer")
            assert r1.ok is True and r1.result == "99"

            helpers = await c1.alist_helpers()
            assert "helpers" in helpers

            # Unknown job tail/kill return (False, "") / False cleanly
            assert await c1.abash_tail(999999) == (False, "")
            assert await c1.akill_bash(999999) is False
        finally:
            await c1.aclose()

    async def test_bash_jobs_and_kill_job_across_stateless_cells(self, tmp_path: Path) -> None:
        c1 = KernelClient(cwd=tmp_path)
        try:
            await c1.astart()
            started = await c1.exec_cell('h = bash("sleep 30"); h.pid')
            assert started.ok is True
            pid = int(started.result)

            listed = await c1.exec_cell('[(j["pid"], j["command"]) for j in bash_jobs()]')
            assert listed.ok is True
            assert f"({pid}, 'sleep 30')" in listed.result

            killed = await c1.exec_cell(f"kill_job({pid}, grace=0.2)")
            assert killed.ok is True
            assert killed.result == "True"

            missing = await c1.exec_cell("kill_job(999999)")
            assert missing.ok is True
            assert missing.result == "False"

            for _ in range(30):
                after = await c1.exec_cell("bash_jobs()")
                if after.ok and after.result == "[]":
                    break
                await asyncio.sleep(0.05)
            assert after.result == "[]"
        finally:
            await c1.aclose()

    async def test_akill_bash_waits_for_exit_even_when_sigterm_ignored(self, tmp_path: Path) -> None:
        from quartz.kernel.host_bash import HostBashManager

        events: list[dict[str, object]] = []
        bm = HostBashManager(
            cwd=tmp_path,
            spawn_spec=lambda _cmd: (None, {}),
            on_bg_update=lambda *_args: None,
            on_event=events.append,
        )
        try:
            started = bm.start_bash("trap '' TERM; sleep 30", timeout=30.0)
            pid = int(started["pid"])
            assert len(bm.running_jobs()) == 1

            # Give the shell a moment to install its SIGTERM trap.
            await asyncio.sleep(0.1)
            killed = await bm.akill_job(pid, grace=0.2)
            assert killed is True
            assert bm.running_jobs() == []
            assert bm.running_count() == 0
        finally:
            bm.close_all()

    def test_sync_start_works_across_multiple_asyncio_run_loops(self, tmp_path: Path) -> None:
        io_loop = get_kernel_bridge().loop
        assert io_loop.is_running()

        client = KernelClient(cwd=tmp_path)
        client.start()
        try:
            r1 = asyncio.run(client.exec_cell("10"))
            assert r1.ok is True and r1.result == "10"

            r2 = asyncio.run(client.exec_cell("10 + 5"))
            assert r2.ok is True and r2.result == "15"

            assert "helpers" in client.list_helpers()
        finally:
            client.close()


class TestHostRpcHandler:
    async def test_bash_jobs_and_kill_rpc(self, tmp_path: Path) -> None:
        from quartz.kernel.host_bash import HostBashManager

        bm = HostBashManager(
            cwd=tmp_path,
            spawn_spec=lambda _cmd: (None, {}),
            on_bg_update=lambda *_args: None,
            on_event=lambda _ev: None,
        )
        handler = HostRpcHandler(cwd=tmp_path, bash_manager=bm)
        try:
            started = await handler._handle_bash_rpc("bash.start", {"command": "sleep 30"})
            pid = int(started["pid"])

            listed = await handler._handle_bash_rpc("bash.jobs", {})
            assert [int(j["pid"]) for j in listed["jobs"]] == [pid]

            killed = await handler._handle_bash_rpc("bash.kill", {"pid": pid, "grace": 0.2})
            assert killed == {"killed": True}
            assert await handler._handle_bash_rpc("bash.kill", {"pid": 999999}) == {"killed": False}
        finally:
            bm.close_all()


# --- from test_async_kernel.py ---

def test_async_protocol_conformance(tmp_path: Path) -> None:
    assert isinstance(KernelClient(cwd=tmp_path), CellExecutor)
    assert isinstance(FakeKernel(cwd=tmp_path), CellExecutor)


async def test_fake_kernel_exec_cell_and_wait_event(tmp_path: Path) -> None:
    fake = FakeKernel(cwd=tmp_path)
    res = await fake.exec_cell("x = 1")
    assert res.ok is True
    assert len(fake.cells) == 1

    assert await fake.wait_event(timeout=0.01) is False
    fake.events.append({"type": "event", "kind": "bash-done"})
    assert await fake.wait_event(timeout=0.01) is True


async def test_kernel_client_exec_cell_nonblocking_and_errors(tmp_path: Path) -> None:
    client = KernelClient(cwd=tmp_path)
    try:
        r1 = await client.exec_cell("x = 21 * 2; print('hi'); x")
        assert r1.ok is True
        assert r1.stdout == "hi\n"
        assert r1.result == "42"

        r_err = await client.exec_cell("1 / 0")
        assert r_err.ok is False
        assert "ZeroDivisionError" in r_err.stderr

        # Event loop remains unblocked while cell sleeps
        ticks = 0

        async def _ticker() -> None:
            nonlocal ticks
            for _ in range(5):
                await asyncio.sleep(0.02)
                ticks += 1

        ticker = asyncio.create_task(_ticker())
        r_sleep = await client.exec_cell("import time; time.sleep(0.15); 'done'")
        await ticker
        assert r_sleep.ok is True
        assert r_sleep.result == "'done'"
        assert ticks == 5

        # Concurrent exec_cell calls both complete cleanly
        c1, c2 = await asyncio.gather(
            client.exec_cell("42 + 1"),
            client.exec_cell("42 + 2"),
        )
        assert c1.ok is True and c1.result == "43"
        assert c2.ok is True and c2.result == "44"
    finally:
        client.close()


async def test_kernel_client_exec_cell_timeout_and_cancel(tmp_path: Path) -> None:
    client = KernelClient(cwd=tmp_path)
    try:
        # Timeout interrupts the long-running cell and returns TimeoutError result with retry hint
        res = await client.exec_cell("import time; time.sleep(5.0)", timeout=0.2)
        assert res.ok is False
        assert "TimeoutError" in res.stderr
        assert client._active_procs == {}

        # Task cancellation leaves kernel usable and cleans up active processes
        task = asyncio.create_task(client.exec_cell("import time; time.sleep(5.0)", timeout=10.0))
        await asyncio.sleep(0.1)
        task.cancel()
        cancelled = False
        with contextlib.suppress(asyncio.CancelledError):
            await task
            cancelled = True
        assert cancelled is False

        # Kernel still works after interrupt
        await asyncio.sleep(0.05)
        r_after = await client.exec_cell("1 + 1")
        assert r_after.ok is True
        assert r_after.result == "2" 
    finally:
        client.close()


async def test_kernel_client_exec_cell_unexpected_exit(tmp_path: Path) -> None:
    client = KernelClient(cwd=tmp_path)
    try:
        await client.exec_cell("a = 1")
        task = asyncio.create_task(client.exec_cell("import os, time; time.sleep(0.05); os._exit(1)"))
        res = await task
        assert res.ok is False
        assert "exited unexpectedly" in res.stderr
    finally:
        client.close()


async def test_kernel_client_wait_event_bash_timeout_cancel(tmp_path: Path) -> None:
    client = KernelClient(cwd=tmp_path)
    try:
        await client.exec_cell("pass")

        # Timeout returns False and cleans up waiter
        assert await client.wait_event(timeout=0.05) is False
        assert client._event_waiters == []

        # Cancellation cleans up waiter
        waiter = asyncio.create_task(client.wait_event(timeout=5.0))
        await asyncio.sleep(0.03)
        assert len(client._event_waiters) == 1
        waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiter
        assert client._event_waiters == []

        # Background bash() completion wakes wait_event immediately
        r_bg = await client.exec_cell("h = bash('sleep 0.1 && echo ok-async')")
        assert r_bg.ok is True

        t0 = time.monotonic()
        got_event = await client.wait_event(timeout=3.0)
        elapsed = time.monotonic() - t0
        assert got_event is True
        assert elapsed < 2.0

        # Calling wait_event when events are already pending returns True immediately
        assert await client.wait_event(timeout=0.0) is True

        events = client.drain_events()
        assert any(ev.get("event") == "bash_done" for ev in events)
    finally:
        client.close()


# --- from test_kernel_protocol.py ---

def test_kernel_client_conforms_to_protocols(tmp_path: Path) -> None:
    client = KernelClient(cwd=tmp_path)
    assert isinstance(client, CellExecutor)
    assert isinstance(client, KernelIntrospector)
    assert isinstance(client, Kernel)


def test_fake_kernel_conforms_to_protocols(tmp_path: Path) -> None:
    fake = FakeKernel(cwd=tmp_path)
    assert isinstance(fake, CellExecutor)
    assert isinstance(fake, KernelIntrospector)
    assert isinstance(fake, Kernel)


async def test_fake_kernel_lifecycle(tmp_path: Path) -> None:
    fake = FakeKernel(cwd=tmp_path)
    assert fake.started is False
    fake.start()
    assert fake.started is True

    fake.configure(headless=True, background_check_every=10.0)
    assert fake.configured["headless"] is True
    assert fake.configured["background_check_every"] == 10.0

    res = await fake.exec_cell("x = 1")
    assert res.ok is True
    assert len(fake.cells) == 1

    fake.close()
    assert fake.closed is True


# --- from test_stateless_kernel.py ---

async def _wait_for_event(kernel: KernelClient, kind: str, timeout: float = 5.0) -> dict[str, object]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        for ev in kernel.drain_events():
            if ev.get("event") == kind:
                return ev
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise AssertionError(f"Timed out waiting for kernel event {kind!r}")
        await kernel.wait_event(timeout=min(remaining, 0.5))


async def test_stateless_isolation_vars_cwd_and_env(tmp_path: Path) -> None:
    sub = tmp_path / "subdir"
    sub.mkdir()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r1 = await kernel.exec_cell(
            f"x = 42\nos.chdir({str(sub)!r})\nos.environ['QUARTZ_EPHEMERAL'] = 'yes'\nprint(x, Path.cwd().name)"
        )
        assert r1.ok, r1.stderr
        assert "42 subdir" in r1.stdout

        r2 = await kernel.exec_cell(
            "import os\n"
            "has_x = 'x' in globals()\n"
            "print(has_x, Path.cwd().resolve(), os.environ.get('QUARTZ_EPHEMERAL'))"
        )
        assert r2.ok, r2.stderr
        assert f"False {tmp_path.resolve()} None" in r2.stdout
    finally:
        await kernel.aclose()


async def test_zero_idle_worker_processes(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        # No long-lived worker process should be running when idle.
        assert getattr(kernel, "_active_proc", None) is None
        assert getattr(kernel, "_raw_proc", None) is None

        res = await kernel.exec_cell("print(1 + 2)")
        assert res.ok and res.stdout.strip() == "3"

        # After cell completion, no subprocess remains alive.
        assert getattr(kernel, "_active_proc", None) is None
        assert getattr(kernel, "_raw_proc", None) is None
    finally:
        await kernel.aclose()


async def test_tool_chaining_auto_import_and_top_level_await(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell(
            "write('a.txt', 'alpha\\nbeta\\ngamma\\n')\n"
            "edit('a.txt', 'beta', 'BETA')\n"
            "txt = read('a.txt', raw=True)\n"
            "hits = rg('BETA', '.')\n"
            "await asyncio.sleep(0.01)\n"
            "json.dumps({'lines': len(txt.splitlines()), 'hit': 'BETA' in hits})"
        )
        assert res.ok, res.stderr
        assert '"lines": 3' in (res.result or "")
        assert '"hit": true' in (res.result or "")
    finally:
        await kernel.aclose()


async def test_host_managed_background_bash_survives_cell_exit(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r1 = await kernel.exec_cell("h = bash('sleep 0.25 && echo BG_SURVIVED')\nprint(h.pid)")
        assert r1.ok, r1.stderr
        pid = int(r1.stdout.strip())
        assert pid > 0
        # Cell exited, yet job is still tracked on host.
        assert kernel.running_bash_count() >= 1
        jobs = kernel.running_bash_jobs()
        assert any(j.get("pid") == pid for j in jobs)

        ev = await _wait_for_event(kernel, "bash_done", timeout=5.0)
        assert ev["pid"] == pid
        assert ev["exit_code"] == 0
        assert "BG_SURVIVED" in str(ev.get("tail", ""))
        assert kernel.running_bash_count() == 0
    finally:
        await kernel.aclose()


async def test_awaited_bash_inside_cell_emits_no_duplicate_done_event(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r = await kernel.exec_cell("res = await bash('echo INLINE_AWAIT')\nprint(res.exit_code, res.output.strip())")
        assert r.ok, r.stderr
        assert "0 INLINE_AWAIT" in r.stdout
        await asyncio.sleep(0.05)
        done_events = [e for e in kernel.drain_events() if e.get("event") == "bash_done"]
        assert done_events == []
    finally:
        await kernel.aclose()


async def test_remote_bash_handle_methods_inside_cell(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r = await kernel.exec_cell(
            "h = bash('echo line1; sleep 0.2; echo line2')\n"
            "assert h.pid > 0\n"
            "assert h.running\n"
            "res = await h\n"
            "assert not h.running\n"
            "assert h.poll() is not None\n"
            "assert 'line2' in h.tail(5)\n"
            "assert 'line1' in h.output()\n"
            "print('ok', res.exit_code)"
        )
        assert r.ok, r.stderr
        assert "ok 0" in r.stdout
    finally:
        await kernel.aclose()


async def test_headless_bash_runs_inline(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.configure(headless=True)
    kernel.start()
    try:
        r1 = await kernel.exec_cell("h = bash('echo HEADLESS_OK')")
        assert r1.ok, r1.stderr
        assert "HEADLESS_OK" in r1.stdout
    finally:
        await kernel.aclose()


async def test_cell_crash_does_not_affect_next_cell(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r1 = await kernel.exec_cell("import os; os._exit(9)")
        assert not r1.ok
        r2 = await kernel.exec_cell("print('still_clean')")
        assert r2.ok and "still_clean" in r2.stdout
    finally:
        await kernel.aclose()


async def test_cell_timeout_and_interrupt(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r_to = await kernel.exec_cell("import time; time.sleep(10)", timeout=0.3)
        assert not r_to.ok
        assert "timed out" in r_to.stderr.lower()

        task = asyncio.create_task(kernel.exec_cell("import time; time.sleep(10)", timeout=10.0))
        await asyncio.sleep(0.15)
        kernel.interrupt()
        r_int = await asyncio.wait_for(task, timeout=3.0)
        assert not r_int.ok

        r_next = await kernel.exec_cell("print('recovered')")
        assert r_next.ok and "recovered" in r_next.stdout
    finally:
        await kernel.aclose()


def test_snapshots_module_and_dill_removed(tmp_path: Path) -> None:
    assert importlib.util.find_spec("quartz.kernel.snapshots") is None
    root = Path(__file__).resolve().parents[2]
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    deps = pyproject["project"]["dependencies"]
    assert not any(d.lower().startswith("dill") for d in deps)
    client = KernelClient(cwd=tmp_path)
    assert isinstance(client, CellExecutor)
    assert isinstance(client, KernelIntrospector)
    assert isinstance(client, Kernel)
    assert not hasattr(client, "snapshot")
    assert not hasattr(client, "restore")
    assert not hasattr(client, "list_vars")


def test_tool_description_and_prompt_describe_stateless_execution() -> None:
    from quartz.core.loop import TOOLS
    from quartz.core.prompt import PROMPT_CORE

    tool_desc = TOOLS[0]["function"]["description"].lower()
    header = PROMPT_CORE.lower()
    assert "stateless" in tool_desc
    assert "persist across calls" not in tool_desc or "do not persist" in tool_desc
    assert "stateless" in header
    assert "do not persist" in header


# --- from test_history.py ---

def test_search_history_and_read_session(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    s1 = Session.create(proj_a, sessions_dir=sessions_dir)
    s1.set_name("Tailscale Setup")
    s1.save_messages(
        [
            {"role": "user", "content": "How do we expose quartz-web on tailscale?"},
            {"role": "assistant", "content": "Bind quartz-web to the tailscale IP 100.64.0.1."},
        ]
    )

    s2 = Session.create(proj_b, sessions_dir=sessions_dir)
    s2.set_name("Watchlist")
    s2.save_messages(
        [
            {"role": "user", "content": "Track NVDA and AAPL in morning briefing."},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Added NVDA and AAPL."},
                    {"type": "tool_use", "name": "write"},
                ],
            },
        ]
    )

    # Sync FTS5 index into the DB alongside sessions_dir
    idx = get_session_index(sessions_dir)
    idx.sync_dir(sessions_dir)
    db_path = idx._db.path

    listed = list_sessions(limit=10, db_path=db_path)
    assert len(listed) == 2
    assert {item["sessionId"] for item in listed} == {s1.id, s2.id}

    filtered = list_sessions(limit=10, cwd=str(proj_a), db_path=db_path)
    assert [item["sessionId"] for item in filtered] == [s1.id]

    hits = search_history("tailscale", db_path=db_path)
    assert len(hits) == 1
    assert hits[0]["sessionId"] == s1.id
    assert "tailscale" in hits[0]["snippet"].lower()

    loaded = read_session(s2.id, sessions_dir=sessions_dir)
    assert loaded["sessionId"] == s2.id
    assert loaded["title"] == "Watchlist"
    assert loaded["totalMessages"] == 2
    assert loaded["messages"][0]["role"] == "user"
    assert "NVDA" in loaded["messages"][0]["text"]
    assert "[tool_use: write]" in loaded["messages"][1]["text"]

    tail = read_session(s2.id, limit=1, offset=-1, sessions_dir=sessions_dir)
    assert tail["offset"] == 1
    assert len(tail["messages"]) == 1
    assert tail["messages"][0]["role"] == "assistant"


# --- from test_worker_launch.py ---

def _make_manager(tmp_path: Path) -> HostBashManager:
    return HostBashManager(
        cwd=tmp_path,
        spawn_spec=lambda _cmd: (None, {}),
        on_bg_update=lambda _n, _jobs: None,
        on_event=lambda _ev: None,
    )


def test_is_worker_command_detection() -> None:
    assert is_worker_command('quartz -p "fix tests" --cwd .') is True
    assert is_worker_command('/venv/bin/python -m quartz -p "hi" --cwd .') is True
    assert is_worker_command("cd /repo && python3 -m quartz --prompt 'go'") is True
    assert is_worker_command("pytest -q tests/") is False
    assert is_worker_command("echo quartz") is False


@pytest.mark.asyncio
async def test_running_jobs_label_workers_as_subagents(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path)
    try:
        shell = mgr.start_bash(f"{sys.executable} -c 'import time; time.sleep(5)'")
        worker = mgr.start_bash(
            f"{sys.executable} -c 'import time; time.sleep(5)'",
            is_worker=True,
        )
        jobs = {j["pid"]: j for j in mgr.running_jobs()}
        assert jobs[int(shell["pid"])]["kind"] == "bash"
        assert jobs[int(worker["pid"])]["kind"] == "subagent"
        assert "steerable" not in jobs[int(worker["pid"])]
    finally:
        await mgr.akill_job(int(shell["pid"]), grace=0.2)
        await mgr.akill_job(int(worker["pid"]), grace=0.2)
        mgr.close_all()


# --- from test_worker_and_client_perf.py ---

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


async def test_cell_timeout_message_tells_model_how_to_retry(tmp_path: Path) -> None:
    client = KernelClient(cwd=tmp_path)
    await client.astart()
    try:
        res = await client.exec_cell("import time; time.sleep(5.0)", timeout=0.2)
    finally:
        client.close()
    assert not res.ok
    assert "timed out after 0.2s" in res.stderr
    assert "[hint]" in res.stderr
    assert "timeout=" in res.stderr
    assert "wait_job" in res.stderr


async def test_detached_bash_survives_client_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(tmp_path / "bgjobs"))
    c1 = KernelClient(cwd=tmp_path)
    await c1.astart()
    r = await c1.exec_cell(
        "h = bash('echo DET1; sleep 0.3; echo DET2', timeout=30, detach=True); print(h.pid)"
    )
    assert r.ok, r.stderr
    pid = int(r.stdout.strip().splitlines()[-1])
    c1.close()
    c2 = KernelClient(cwd=tmp_path)
    await c2.astart()
    try:
        r2 = await c2.exec_cell(
            f"res = await wait_job({pid}, timeout=25); print(res.exit_code); print(res.output)"
        )
        assert r2.ok, r2.stderr
        assert "DET1" in r2.stdout and "DET2" in r2.stdout
    finally:
        c2.close()


async def test_detached_bash_kill_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(tmp_path / "bgjobs"))
    client = KernelClient(cwd=tmp_path)
    await client.astart()
    try:
        r = await client.exec_cell(
            "h = bash('echo STARTED; sleep 20', timeout=None, detach=True); print(h.pid)"
        )
        assert r.ok, r.stderr
        pid = int(r.stdout.strip().splitlines()[-1])
        r2 = await client.exec_cell(
            "for _i in range(100):\n"
            f"    if 'STARTED' in job_output({pid}): break\n"
            "    time.sleep(0.1)\n"
            f"print(kill_job({pid})); out = await wait_job({pid}, timeout=25); "
            "print(out.timed_out); print(out.exit_code)"
        )
        assert r2.ok, r2.stderr
        assert "True" in r2.stdout and "False" in r2.stdout
    finally:
        client.close()


async def test_detached_bash_appears_in_jobs_same_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a detached start must reach ``/jobs`` in its own session.

    Detached starts emit no tracked start/done callback, so the pushed
    ``bg_jobs`` cache stayed empty and ``/jobs`` reported no jobs even though
    the manager's live list already merged the on-disk registry entry.
    """
    from types import SimpleNamespace

    from quartz.core.commands.session_cmds import cmd_jobs

    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(tmp_path / "bgjobs"))
    client = KernelClient(cwd=tmp_path)
    await client.astart()
    pid: int | None = None
    try:
        r = await client.exec_cell(
            "h = bash('sleep 20', timeout=None, detach=True); print(h.pid)"
        )
        assert r.ok, r.stderr
        pid = int(r.stdout.strip().splitlines()[-1])
        # The cache is pushed synchronously on start, before any /jobs query.
        assert any(job.get("pid") == pid for job in client._live_bash_jobs())
        result = cmd_jobs(SimpleNamespace(kernel=client), "")
        assert result is not None and result.kind == "list"
        assert any(item.get("pid") == pid for item in result.items)
        assert any("sleep 20" in str(item.get("command", "")) for item in result.items)
        assert client.running_bash_count() == 1
    finally:
        if pid is not None:
            client.kill_bash(pid)
            for _ in range(50):
                if all(job.get("pid") != pid for job in client.running_bash_jobs()):
                    break
                await asyncio.sleep(0.1)
        client.close()


async def test_detached_bash_appears_in_jobs_of_fresh_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a detached job started by client A lists for client B.

    Client B never launched the job, so no push can ever reach its cache:
    only a live read of the shared on-disk registry (via ``/jobs``) can
    show the job, and only a live read can drop it again after it ends.
    """
    from types import SimpleNamespace

    from quartz.core.commands.session_cmds import cmd_jobs

    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(tmp_path / "bgjobs"))
    c1 = KernelClient(cwd=tmp_path)
    await c1.astart()
    c2: KernelClient | None = None
    pid: int | None = None
    try:
        r = await c1.exec_cell(
            "h = bash('sleep 20', timeout=None, detach=True); print(h.pid)"
        )
        assert r.ok, r.stderr
        pid = int(r.stdout.strip().splitlines()[-1])
        c2 = KernelClient(cwd=tmp_path)
        await c2.astart()
        jobs = c2.running_bash_jobs()
        assert any(job.get("pid") == pid for job in jobs)
        assert any(job.get("kind") == "bash-detached" for job in jobs if job.get("pid") == pid)
        result = cmd_jobs(SimpleNamespace(kernel=c2), "")
        assert result is not None and result.kind == "list"
        assert any(item.get("pid") == pid for item in result.items)
        assert c2.running_bash_count() == 1
        # Finish is also invisible to B's cache: the live read must drop it.
        c2.kill_bash(pid)
        for _ in range(50):
            if all(job.get("pid") != pid for job in c2.running_bash_jobs()):
                break
            await asyncio.sleep(0.1)
        assert all(job.get("pid") != pid for job in c2.running_bash_jobs())
    finally:
        if pid is not None:
            (c2 or c1).kill_bash(pid)
        if c2 is not None:
            c2.close()
        c1.close()
async def test_detached_bash_completion_wakes_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(tmp_path / "bgjobs"))
    client = KernelClient(cwd=tmp_path)
    await client.astart()
    try:
        r = await client.exec_cell(
            "h = bash('echo DETDONE; sleep 0.3; echo FIN', timeout=30, detach=True, "
            "check_every=0.5); print(h.pid)"
        )
        assert r.ok, r.stderr
        pid = int(r.stdout.strip().splitlines()[-1])
        ev = await _wait_for_event(client, "bash_done", timeout=6.0)
        assert ev["pid"] == pid
        assert ev["exit_code"] == 0
        assert ev.get("detached") is True
        assert "FIN" in str(ev.get("tail", ""))
    finally:
        await client.aclose()


async def test_detached_bash_check_every_ticks_wake_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(tmp_path / "bgjobs"))
    client = KernelClient(cwd=tmp_path)
    await client.astart()
    try:
        r = await client.exec_cell(
            "h = bash('echo TICKSTART; sleep 2; echo TICKEND', timeout=30, detach=True, "
            "check_every=0.5); print(h.pid)"
        )
        assert r.ok, r.stderr
        pid = int(r.stdout.strip().splitlines()[-1])
        events: list[dict[str, object]] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 8.0
        while loop.time() < deadline:
            if await client.wait_event(timeout=0.5):
                events.extend(client.drain_events())
            if any(e.get("event") == "bash_done" and e.get("pid") == pid for e in events):
                break
        kinds = [str(e.get("event")) for e in events if e.get("pid") == pid]
        assert "bash_tick" in kinds, kinds
        assert "bash_done" in kinds, kinds
        assert kinds.index("bash_tick") < kinds.index("bash_done"), kinds
        tick = next(e for e in events if e.get("event") == "bash_tick")
        assert tick["pid"] == pid
        assert float(tick["elapsed"]) >= 0.4  # type: ignore[arg-type]
        assert "TICKSTART" in str(tick.get("tail", ""))
    finally:
        await client.aclose()


async def test_detached_bash_completion_wakes_without_check_every(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(tmp_path / "bgjobs"))
    events: list[dict[str, object]] = []
    bm = HostBashManager(
        cwd=tmp_path,
        spawn_spec=lambda _cmd: (None, {}),
        on_bg_update=lambda *_args: None,
        on_event=events.append,
    )
    try:
        started = bm.start_bash("echo ONLYDONE; sleep 0.2", timeout=30.0, detach=True)
        pid = int(started["pid"])
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 6.0
        while loop.time() < deadline:
            if any(e.get("event") == "bash_done" and e.get("pid") == pid for e in events):
                break
            await asyncio.sleep(0.05)
        done = [e for e in events if e.get("event") == "bash_done" and e.get("pid") == pid]
        assert len(done) == 1, events
        assert done[0]["exit_code"] == 0
        assert "ONLYDONE" in str(done[0].get("tail", ""))
        assert not [e for e in events if e.get("event") == "bash_tick" and e.get("pid") == pid]
    finally:
        bm.close_all()


async def test_detached_bash_adoption_wakes_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(tmp_path / "bgjobs"))
    client_a = KernelClient(cwd=tmp_path)
    await client_a.astart()
    r = await client_a.exec_cell(
        "h = bash('echo ADOPT1; sleep 2; echo ADOPT2', timeout=30, detach=True, "
        "check_every=0.5); print(h.pid)"
    )
    assert r.ok, r.stderr
    pid = int(r.stdout.strip().splitlines()[-1])
    client_a.close()

    client_b = KernelClient(cwd=tmp_path)
    await client_b.astart()
    try:
        ev = await _wait_for_event(client_b, "bash_done", timeout=8.0)
        assert ev["pid"] == pid
        assert ev["exit_code"] == 0
        assert "ADOPT2" in str(ev.get("tail", ""))
    finally:
        await client_b.aclose()

    # Already-finished choice: a later session does not replay the completion.
    client_c = KernelClient(cwd=tmp_path)
    await client_c.astart()
    try:
        await asyncio.sleep(1.2)
        replayed = [
            e for e in client_c.drain_events() if e.get("event") == "bash_done" and e.get("pid") == pid
        ]
        assert replayed == []
    finally:
        await client_c.aclose()

def test_bash_tick_event_formats_as_notice() -> None:
    from quartz.core.background import format_bash_events

    out = format_bash_events(
        [
            {
                "event": "bash_tick",
                "pid": 123,
                "command": "sleep 30",
                "elapsed": 30.0,
                "tail": "hello\n",
                "detached": True,
                "kind": "bash-detached",
                "check_every": 5,
            }
        ]
    )
    assert out is not None and "hello" in out
    assert "[bash-tick pid:123] [detached] elapsed:30.0s every 5s" in out


async def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out waiting for detached watcher event")


def _fake_detached_job(tmp_path: Path, output: str) -> tuple[Path, dict[str, Any]]:
    import os

    job_dir = tmp_path / "job"
    job_dir.mkdir(exist_ok=True)
    (job_dir / "output.log").write_text(output, encoding="utf-8")
    meta: dict[str, Any] = {
        "pid": os.getpid(),  # alive for DetachedJobRegistry.is_alive
        "command": "fake",
        "started_at": time.time(),
        "check_every": 0.1,
    }
    return job_dir, meta


def _finish_detached_job(job_dir: Path) -> None:
    import json

    (job_dir / "result.json").write_text(
        json.dumps({"exit_code": 0, "duration": 1.0, "timed_out": False}),
        encoding="utf-8",
    )


async def test_detached_watcher_suppresses_unchanged_tick_tail(tmp_path: Path) -> None:
    from quartz.kernel.detached_watcher import watch_detached_job

    job_dir, meta = _fake_detached_job(
        tmp_path, "line1\nline2\nline3\nline4\nline5\n"
    )
    events: list[dict[str, Any]] = []
    task = asyncio.create_task(
        watch_detached_job(job_dir, meta, on_event=events.append, check_every=0.1)
    )
    try:
        await _wait_until(
            lambda: any(e.get("event") == "bash_tick" for e in events)
        )
        await asyncio.sleep(0.35)  # several further intervals, unchanged tail
        ticks = [e for e in events if e.get("event") == "bash_tick"]
        assert len(ticks) == 1, events
        assert ticks[0]["tail"] == "line3\nline4\nline5\n"  # last 3 lines only
        assert ticks[0].get("kind") == "bash-detached"
        assert ticks[0].get("detached") is True
        assert ticks[0].get("check_every") == 0.1
        _finish_detached_job(job_dir)
        await asyncio.wait_for(task, timeout=3.0)
        kinds = [str(e.get("event")) for e in events]
        assert kinds == ["bash_tick", "bash_done"], kinds
        assert "line1" in str(events[-1].get("tail", ""))  # done tail stays 30 lines
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def test_detached_watcher_emits_tick_per_changed_tail(tmp_path: Path) -> None:
    from quartz.kernel.detached_watcher import watch_detached_job

    job_dir, meta = _fake_detached_job(tmp_path, "a1\na2\na3\na4\n")
    events: list[dict[str, Any]] = []
    task = asyncio.create_task(
        watch_detached_job(job_dir, meta, on_event=events.append, check_every=0.1)
    )

    def ticks() -> list[dict[str, Any]]:
        return [e for e in events if e.get("event") == "bash_tick"]

    try:
        await _wait_until(lambda: len(ticks()) >= 1)
        assert ticks()[0]["tail"] == "a2\na3\na4\n"
        (job_dir / "output.log").write_text("a1\na2\na3\na4\na5\n", encoding="utf-8")
        await _wait_until(lambda: len(ticks()) >= 2)
        assert ticks()[1]["tail"] == "a3\na4\na5\n"
        (job_dir / "output.log").write_text(
            "a1\na2\na3\na4\na5\na6\n", encoding="utf-8"
        )
        await _wait_until(lambda: len(ticks()) >= 3)
        assert ticks()[2]["tail"] == "a4\na5\na6\n"
        _finish_detached_job(job_dir)
        await asyncio.wait_for(task, timeout=3.0)
        kinds = [str(e.get("event")) for e in events]
        assert kinds[-1] == "bash_done", kinds
        assert kinds.index("bash_tick") < kinds.index("bash_done"), kinds
        assert len({str(e.get("tail", "")) for e in ticks()}) == len(ticks())
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
