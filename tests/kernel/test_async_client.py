"""Tests for native asyncio stateless one-shot KernelClient, HostRpcHandler, and KernelIOLoop."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

from quartz.kernel.client import KernelClient
from quartz.kernel.host_rpc import HostRpcHandler
from quartz.kernel.io_loop import get_kernel_io_loop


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
            assert client._active_proc is None

            res = await client.exec_cell("val = 6 * 7; val")
            assert res.ok is True
            assert res.result == "42"
            assert client._active_proc is None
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
            spawn_spec=lambda _cmd: (None, None, None),
            on_bg_update=lambda *_args: None,
            on_event=events.append,
            bridge_enabled=lambda: False,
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
        io_loop = get_kernel_io_loop()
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
    def test_rejects_unsupported_bridge_tool(self, tmp_path: Path) -> None:
        handler = HostRpcHandler(cwd=tmp_path)
        res = handler.exec_bridge_sync({"tool": "rm", "argv": ["-rf", "/"]})
        assert res["exit_code"] == 126
        assert "Unsupported bridge tool" in res["stderr"]

    async def test_bash_jobs_and_kill_rpc(self, tmp_path: Path) -> None:
        from quartz.kernel.host_bash import HostBashManager

        bm = HostBashManager(
            cwd=tmp_path,
            spawn_spec=lambda _cmd: (None, None, None),
            on_bg_update=lambda *_args: None,
            on_event=lambda _ev: None,
            bridge_enabled=lambda: False,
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
