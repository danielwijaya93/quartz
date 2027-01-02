"""Focused regression tests for kernel and helper fixes."""

from __future__ import annotations

import asyncio
import datetime
import io
import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from quartz.kernel.bash_jobs import BashHandle, RemoteBashHandle
from quartz.kernel.cron import CronSchedule, HostCronManager, _CronJob, parse_schedule
from quartz.kernel.detached_jobs import DetachedJobRegistry
from quartz.kernel.exec_cell import _auto_import_for_ast
from quartz.kernel.helpers import fs, loader, search
from quartz.kernel.helpers.env import _same_python_env
from quartz.kernel.host_bash import HostBashManager
from quartz.kernel.host_channel import HostChannel
from quartz.kernel.host_rpc import HostRpcHandler
from quartz.kernel.outline import _brace_block_end, outline
from quartz.kernel.pycheck import check_python_source
from quartz.kernel.warm_pool import WarmWorkerPool
from quartz.kernel.zygote import ZygoteClient, ZygoteProcess


def test_auto_import_top_level_await_and_multiple_submodules() -> None:
    import ast

    code = "await asyncio.sleep(0)\n_ = (urllib.parse.quote('a'), urllib.request.urlopen)"
    tree = ast.parse(code, "<ipython>", "exec")
    ns: dict[str, Any] = {}
    _auto_import_for_ast(tree, code, ns)
    assert "asyncio" in ns
    assert "urllib" in ns
    assert hasattr(ns["urllib"], "parse")
    assert hasattr(ns["urllib"], "request")


async def test_zygote_status_readable_ignores_blocking_io_error(monkeypatch: pytest.MonkeyPatch) -> None:
    r_fd, w_fd = os.pipe()
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(loop=loop)
    writer = MagicMock()
    proc = ZygoteProcess(pid=99999, stdin=writer, stdout=reader, stderr=reader, status_fd=r_fd, loop=loop)
    try:

        def _raise_block(_fd: int, _n: int) -> bytes:
            raise BlockingIOError(11, "Resource temporarily unavailable")

        monkeypatch.setattr(os, "read", _raise_block)
        proc._on_status_readable()
        assert proc.returncode is None
        assert not proc._exit_fut.done()
    finally:
        proc._finish(0)
        os.close(w_fd)


def test_zygote_request_fork_keeps_live_zygote_with_active_children() -> None:
    client = ZygoteClient(pkg_root=".")
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    fake_sock = MagicMock()
    fake_sock.sendmsg.return_value = 100
    fake_sock.recv.return_value = b'{"error":"temporary"}\n'

    shutdown_called = False

    def _fake_shutdown() -> None:
        nonlocal shutdown_called
        shutdown_called = True

    client._proc = fake_proc
    client._sock = fake_sock
    client._active_children = 1
    client._shutdown_locked = _fake_shutdown  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="Zygote fork error"):
        client._request_fork(cwd=".", env={}, pass_fds=(0, 1, 2, 3))
    assert not shutdown_called


async def test_warm_pool_acquire_shields_warm_task() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    spawns = 0

    async def _spawn() -> Any:
        nonlocal spawns
        spawns += 1
        p = MagicMock()
        p.returncode = None
        p.pid = 100 + spawns
        if spawns == 1:
            started.set()
            await release.wait()
        return p

    pool = WarmWorkerPool(
        enabled=True,
        idle_ttl=0.0,
        fingerprint=lambda: ("fp",),
        spawn=_spawn,
        kill_proc_group=lambda *_a, **_k: None,
        is_closed=lambda: False,
    )
    pool.schedule()
    await started.wait()

    t1 = asyncio.create_task(pool.acquire())
    t2 = asyncio.create_task(pool.acquire())
    await asyncio.sleep(0.02)
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1

    release.set()
    proc = await asyncio.wait_for(t2, timeout=2.0)
    assert proc.pid == 101
    assert pool._warm_task is not None
    assert not pool._warm_task.cancelled()
    pool.discard()


def test_detached_find_prefers_running_and_newest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(tmp_path))
    reg = DetachedJobRegistry(lambda _cmd: (None, {}))

    old_finished = tmp_path / "old"
    old_finished.mkdir()
    (old_finished / "meta.json").write_text(json.dumps({"pid": 4242, "started_at": 100.0}), encoding="utf-8")
    (old_finished / "result.json").write_text(json.dumps({"exit_code": 0}), encoding="utf-8")

    cur_running = tmp_path / "cur"
    cur_running.mkdir()
    (cur_running / "meta.json").write_text(json.dumps({"pid": 4242, "started_at": 200.0}), encoding="utf-8")

    monkeypatch.setattr(DetachedJobRegistry, "is_alive", staticmethod(lambda d, _m: d == cur_running))
    found = reg.find(4242)
    assert found is not None
    assert found[0] == cur_running


def test_host_bash_poll_dead_detached_without_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jobs_dir = tmp_path / "bg"
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(jobs_dir))
    dead_dir = jobs_dir / "dead1"
    dead_dir.mkdir(parents=True)
    (dead_dir / "meta.json").write_text(
        json.dumps({"pid": 999999, "command": "sleep 9", "started_at": time.time() - 5.0}),
        encoding="utf-8",
    )
    (dead_dir / "output.log").write_text("boom\n", encoding="utf-8")
    monkeypatch.setattr(DetachedJobRegistry, "is_alive", staticmethod(lambda _d, _m: False))

    bm = HostBashManager(
        cwd=tmp_path,
        spawn_spec=lambda _c: (None, {}),
        on_event=lambda _e: None,
        adopt_detached=False,
    )
    polled = bm.poll_job(999999)
    assert polled["found"] is True
    assert polled["running"] is False
    assert polled["result"] is not None
    assert polled["result"]["pid"] == 999999
    assert polled["result"]["exit_code"] == -1
    assert "boom" in polled["result"]["output"]


def test_bash_handle_byte_cap_and_remote_pid_fallback(tmp_path: Path) -> None:
    log_path = tmp_path / "big.log"
    log_path.write_text("H" * (1024 * 1024) + "M" * (4 * 1024 * 1024) + "T" * (1024 * 1024), encoding="utf-8")
    h = object.__new__(BashHandle)
    h._output_path = log_path
    h.dropped_lines = 0
    snap = h._read_snapshot()
    assert "bytes truncated" in snap
    assert str(log_path) in snap
    assert h.dropped_lines >= 1
    assert snap.startswith("H") and snap.endswith("T")

    res = RemoteBashHandle._to_result({"exit_code": 0, "output": "ok", "duration": 0.1}, default_pid=777)
    assert res.pid == 777


async def test_host_channel_rpc_propagates_key_error_and_value_error() -> None:
    loop = asyncio.get_running_loop()
    buf = io.StringIO()
    ch = HostChannel(proto_out=buf)

    async def _call(err_type: str) -> None:
        task = asyncio.create_task(ch.rpc("bash.wait", {"pid": 1}, timeout=2.0))
        await asyncio.sleep(0.01)
        sent = json.loads(buf.getvalue().strip().splitlines()[-1])
        ch.resolve_response(
            loop,
            {"id": sent["id"], "ok": False, "error": "missing", "error_type": err_type},
        )
        await task

    with pytest.raises(KeyError, match="missing"):
        await _call("KeyError")
    with pytest.raises(ValueError, match="missing"):
        await _call("ValueError")


def test_cron_early_fire_does_not_double_fire_same_minute() -> None:
    sched = parse_schedule("*/5 * * * *")
    assert isinstance(sched, CronSchedule)
    events: list[dict[str, Any]] = []
    mgr = HostCronManager(on_event=events.append)
    try:
        scheduled = datetime.datetime(2026, 12, 16, 12, 5, 0).astimezone()
        early_now = scheduled - datetime.timedelta(milliseconds=5)
        job = _CronJob(
            id="cron-1",
            schedule_raw=sched.raw,
            parsed=sched,
            description="every 5 minutes",
            prompt="ping",
            max_runs=None,
            created_at=early_now.timestamp(),
            next_run_dt=scheduled,
            next_run_at=scheduled.timestamp(),
        )
        mgr._jobs["cron-1"] = job
        base_dt = max(early_now, job.next_run_dt) if job.next_run_dt is not None else early_now
        mgr._arm_timer_locked(job, base_dt, now_dt=early_now)
        assert job.next_run_dt is not None
        assert job.next_run_dt > scheduled
        assert job.next_run_dt.minute == 10
    finally:
        mgr.close_all()


async def test_host_rpc_caches_servers_and_forwards_optional_timeout(tmp_path: Path) -> None:
    handler = HostRpcHandler(cwd=tmp_path)
    mgr = MagicMock()
    list_calls = 0

    def _list_servers() -> list[str]:
        nonlocal list_calls
        list_calls += 1
        return ["srv1"]

    seen_kwargs: list[dict[str, Any]] = []

    async def _call_tool(_server: str, _tool: str, **kwargs: Any) -> dict[str, Any]:
        seen_kwargs.append(kwargs)
        return {"ok": True}

    mgr.list_servers = _list_servers
    mgr.call_tool = _call_tool
    handler._host_mcp = mgr

    assert handler.list_allowed_mcp_servers() == ["srv1"]
    assert handler.list_allowed_mcp_servers() == ["srv1"]
    assert list_calls == 1

    frames: list[dict[str, Any]] = []
    await handler.handle_request(
        {"id": "1", "method": "mcp.call_tool", "params": {"server": "srv1", "tool": "t", "arguments": {"a": 1}}},
        frames.append,
    )
    await handler.handle_request(
        {
            "id": "2",
            "method": "mcp.call_tool",
            "params": {"server": "srv1", "tool": "t", "arguments": {"a": 2}, "timeout": 12.5},
        },
        frames.append,
    )
    assert "timeout" not in seen_kwargs[0]
    assert seen_kwargs[1]["timeout"] == 12.5

    handler.reload_mcp()
    assert handler._server_cache is None


def test_fs_atomic_write_preserves_symlink_and_caps_long_line(tmp_path: Path) -> None:
    real = tmp_path / "real.txt"
    real.write_text("old\n", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    fs._atomic_write(link, "new\n")
    assert link.is_symlink()
    assert real.read_text(encoding="utf-8") == "new\n"

    huge = tmp_path / "huge.min.js"
    huge.write_text("a" * 500, encoding="utf-8")
    body, _s, last_read, _total, trunc = fs._read_single(huge, 1, 200, raw=True, char_budget=50)
    assert "[line truncated]" in body
    assert last_read == 1
    assert trunc == 2

    span = fs._find_unique_rstrip_span("line1\n\nline2\n", "line1\n\n")
    assert span is not None
    assert "line1\n\nline2\n"[span[0] : span[1]] == "line1\n\n"
    span_no_nl = fs._find_unique_rstrip_span("line1\n\nline2\n", "line1\n")
    assert span_no_nl is not None
    assert "line1\n\nline2\n"[span_no_nl[0] : span_no_nl[1]] == "line1\n"


def test_search_skips_binary_and_uses_relative_ignore_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_file = tmp_path / "blob.bin"
    bin_file.write_bytes(b"needle\x00binary")
    txt_file = tmp_path / "note.txt"
    txt_file.write_text("needle here\n", encoding="utf-8")
    out = search._rg_python("needle", str(tmp_path), None, 10, True, 0)
    assert "note.txt" in out
    assert "blob.bin" not in out

    # Ancestor named 'build' must not disable excludes for relative path '.'
    build_ancestor = tmp_path / "build" / "proj"
    build_ancestor.mkdir(parents=True)
    monkeypatch.chdir(build_ancestor)
    monkeypatch.setattr(search.shutil, "which", lambda _n: "/usr/bin/rg")
    seen_cmds: list[list[str]] = []

    class _FakeProc:
        def __init__(self, cmd: list[str], **_k: object) -> None:
            seen_cmds.append(cmd)
            self.stdout = io.StringIO("")
            self.stderr = io.StringIO("")

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return 1

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

    monkeypatch.setattr(search.subprocess, "Popen", _FakeProc)
    search.rg("needle", ".")
    assert seen_cmds and any("node_modules" in arg for arg in seen_cmds[0])


def test_pycheck_global_assign_and_pep649_class_annotations() -> None:
    code = (
        "class Foo:\n"
        "    Bar = int\n"
        "    def method(self, x: Bar) -> Bar:\n"
        "        return x\n"
        "    def setter(self) -> None:\n"
        "        global G\n"
        "        G = 1\n"
        "        print(G)\n"
    )
    assert check_python_source(Path("sample.py"), code) == []


def test_outline_ignores_fenced_headings_and_braces_in_strings_comments(tmp_path: Path) -> None:
    md = tmp_path / "doc.md"
    md.write_text("# Real\n```python\n# Not a heading\n```\n## Also Real\n", encoding="utf-8")
    mapped = outline(md)
    assert "# Real" in mapped
    assert "## Also Real" in mapped
    assert "Not a heading" not in mapped

    lines = [
        "function demo() {",
        '  const s = "}"; // }',
        "  /* } */",
        "  return s;",
        "}",
    ]
    assert _brace_block_end(lines, 0) == 5


def test_loader_protected_names_and_hashed_mod_names(tmp_path: Path) -> None:
    for name in ("bash_jobs", "job_output", "wait_job", "kill_job", "list_sessions", "search_history", "read_session"):
        assert name in loader.PROTECTED_NAMES

    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    fa = dir_a / "helpers.py"
    fb = dir_b / "helpers.py"
    fa.write_text("def who():\n    return 'a'\n", encoding="utf-8")
    fb.write_text("def who():\n    return 'b'\n", encoding="utf-8")
    la = loader.load_helpers(project_helpers_path=fa)
    lb = loader.load_helpers(project_helpers_path=fb)
    mod_a = la.functions["who"].__module__
    mod_b = lb.functions["who"].__module__
    try:
        assert mod_a != mod_b
        assert la.functions["who"]() == "a"
        assert lb.functions["who"]() == "b"
    finally:
        sys.modules.pop(mod_a, None)
        sys.modules.pop(mod_b, None)


def test_same_python_env_resolves_symlinks(tmp_path: Path) -> None:
    link = tmp_path / "py_link"
    link.symlink_to(sys.executable)
    assert _same_python_env(link) is True
