"""Stateless CPython cell runner speaking newline-delimited JSON.

Each cell runs in a fresh `__main__` namespace at the session working directory
with `PyCF_ALLOW_TOP_LEVEL_AWAIT`, stdlib auto-imports, built-in REPL helpers,
and host-delegated `bash()` / `spawn()` / `mcp` RPCs.

`KernelWorker` is the composition root: it owns the namespace and the MCP
facade, and delegates. Cell evaluation lives in `exec_cell`, job operations in
`jobs`, and host framing/RPC in `host_channel`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast

from quartz.kernel.bash_jobs import MAX_OUTPUT_CHARS, BashResult, RemoteBashHandle
from quartz.kernel.exec_cell import MAX_REPR_CHARS, eval_cell
from quartz.kernel.helpers import _record_cell_image, _set_todo_rpc, load_helpers
from quartz.kernel.host_channel import HostChannel, install_stdio_shims
from quartz.kernel.jobs import JobOps
from quartz.kernel.types import DEFAULT_INLINE_WAIT_S, INLINE_WAIT_UNSET

__all__ = [
    "MAX_OUTPUT_CHARS",
    "MAX_REPR_CHARS",
    "BashResult",
    "KernelWorker",
    "RemoteBashHandle",
]


class _LazyMCPProxy:
    """Zero-import namespace facade that materializes `worker.mcp` on first use."""

    def __init__(self, worker: KernelWorker) -> None:
        self._worker = worker

    def __getattr__(self, name: str) -> Any:
        return getattr(self._worker.mcp, name)

    def __getitem__(self, key: str) -> Any:
        return self._worker.mcp[key]

    @property
    def impl(self) -> Any:
        """Materialize and return the wrapped MCP implementation."""
        return self._worker.mcp

    def __repr__(self) -> str:
        return repr(self._worker.mcp)


class KernelWorker:
    """Stateless cell execution engine for one-shot subprocesses."""

    def __init__(
        self,
        *,
        proto_out: Any | None = None,
        isolate_stdio: bool = False,
        base_cwd: Path | None = None,
    ) -> None:
        self._channel = HostChannel(proto_out=proto_out, isolate_stdio=isolate_stdio)
        self._base_cwd = (base_cwd or Path.cwd()).resolve()
        self.headless = False
        self.inline_wait_s: float | None = DEFAULT_INLINE_WAIT_S
        self._active_cell_ids: set[str] = set()
        self._exec_lock = asyncio.Lock()
        self._use_host_mcp = os.environ.get("QUARTZ_HOST_MCP") == "1"
        self._mcp_servers_cache: list[str] | None = None
        self._mcp_impl: Any = None
        self._jobs = JobOps(channel=self._channel)
        install_stdio_shims()
        _set_todo_rpc(self._update_todo)
        self._loaded_helpers = load_helpers(cwd=self._base_cwd, include_builtin_metadata=False)

    @property
    def mcp(self) -> Any:
        """Lazily instantiate HostMCPProxy/MCPManager only when a cell accesses `mcp`."""
        if self._mcp_impl is None:
            from quartz.mcp.client import HostMCPProxy, MCPManager

            if self._use_host_mcp:
                proxy = HostMCPProxy(self._channel.rpc, on_image=_record_cell_image)
                if self._mcp_servers_cache is not None:
                    proxy.set_servers(self._mcp_servers_cache)
                self._mcp_impl = proxy
            else:
                self._mcp_impl = MCPManager(cwd=self._base_cwd, on_image=_record_cell_image)
        return self._mcp_impl

    def _build_namespace(self) -> dict[str, Any]:
        """Construct a fresh cell namespace with helpers and runtime primitives."""
        bindings: dict[str, Any] = {
            "Path": Path,
            "os": os,
            "sys": sys,
            "json": json,
            "re": re,
            "asyncio": asyncio,
            "time": time,
            "shutil": shutil,
            "bash": self._jobs.run_bash,
            "spawn": self._jobs.start_bash,
            "bash_jobs": self._jobs.bash_jobs,
            "job_output": self._jobs.job_output,
            "wait_job": self._jobs.wait_job,
            "kill_job": self._jobs.kill_job,
            "cron": self._cron,
            "cron_list": self._cron_list,
            "cron_cancel": self._cron_cancel,
            "list_sessions": self._list_sessions,
            "search_history": self._search_history,
            "read_session": self._read_session,
            "BashHandle": RemoteBashHandle,
            "BashResult": BashResult,
            "mcp": _LazyMCPProxy(self),
            "gather": asyncio.gather,
            **self._loaded_helpers.functions,
        }
        for h in self._loaded_helpers.infos.values():
            func_globals = getattr(h.func, "__globals__", None)
            if h.source in ("global", "project") and isinstance(func_globals, dict):
                for k, v in bindings.items():
                    func_globals.setdefault(k, v)
        return {"__name__": "__main__", "__builtins__": __builtins__, **bindings}

    def configure(
        self,
        *,
        headless: bool | None = None,
        mcp_servers: list[str] | None = None,
        inline_wait_s: float | object | None = INLINE_WAIT_UNSET,
    ) -> None:
        if headless is not None:
            self.headless = bool(headless)
        if inline_wait_s is not INLINE_WAIT_UNSET:
            self.inline_wait_s = None if inline_wait_s is None else max(0.0, float(cast(float, inline_wait_s)))
        if mcp_servers is not None:
            self._mcp_servers_cache = list(mcp_servers)
            if self._mcp_impl is not None and hasattr(self._mcp_impl, "set_servers"):
                self._mcp_impl.set_servers(mcp_servers)

    def _list_sessions(self, limit: int = 20, offset: int = 0, cwd: str | None = None) -> list[dict[str, Any]]:
        resp = self._channel.rpc_sync(
            "history.list_sessions",
            {"limit": int(limit), "offset": int(offset), "cwd": cwd},
            15.0,
        )
        sessions = resp.get("sessions") if isinstance(resp, dict) else None
        return list(sessions) if isinstance(sessions, list) else []

    def _search_history(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        resp = self._channel.rpc_sync(
            "history.search",
            {"query": str(query), "limit": int(limit)},
            15.0,
        )
        results = resp.get("results") if isinstance(resp, dict) else None
        return list(results) if isinstance(results, list) else []

    def _read_session(self, session_id: str, limit: int = 40, offset: int = 0) -> dict[str, Any]:
        resp = self._channel.rpc_sync(
            "history.read_session",
            {"session_id": str(session_id), "limit": int(limit), "offset": int(offset)},
            15.0,
        )
        return dict(resp) if isinstance(resp, dict) else {}

    def _cron(
        self,
        schedule: str,
        prompt: str,
        *,
        max_runs: int | None = None,
        once: bool = False,
    ) -> dict[str, Any]:
        """Schedule a recurring or one-shot prompt via 5-field cron ('*/10 * * * *'), interval ('10m'), or delay ('in 10m')."""
        params: dict[str, Any] = {"schedule": str(schedule), "prompt": str(prompt)}
        if max_runs is not None:
            params["max_runs"] = int(max_runs)
        if once:
            params["once"] = True
        resp = self._channel.rpc_sync("cron.add", params, 15.0)
        return dict(resp) if isinstance(resp, dict) else {}

    def _cron_list(self) -> list[dict[str, Any]]:
        """List active cron jobs in this session."""
        resp = self._channel.rpc_sync("cron.list", {}, 15.0)
        jobs = resp.get("jobs") if isinstance(resp, dict) else None
        return list(jobs) if isinstance(jobs, list) else []

    def _cron_cancel(self, job_id: str) -> bool:
        """Cancel an active cron job by ID (e.g. 'cron-1')."""
        resp = self._channel.rpc_sync("cron.cancel", {"id": str(job_id)}, 15.0)
        return bool(resp.get("cancelled", False)) if isinstance(resp, dict) else False

    def _update_todo(self, todos: list[dict[str, str]]) -> str:
        """Update the user-visible task checklist for multi-step plans (3+ steps)."""
        resp = self._channel.rpc_sync("todo.update", {"todos": todos}, 15.0)
        msg = resp.get("message") if isinstance(resp, dict) else None
        return str(msg) if msg else "Todo list updated."

    async def _exec_cell(self, cell_id: str, code: str) -> dict[str, Any]:
        # Stream bounded stdout chunks so timed-out cells still return partial output.
        chunk_buf: list[str] = []
        chunk_chars = 0
        last_flush = 0.0

        def _flush_chunk(force: bool = False) -> None:
            nonlocal chunk_chars, last_flush
            if not chunk_buf:
                return
            now = time.monotonic()
            if not force and chunk_chars < 512 and (now - last_flush) < 0.15:
                return
            text = "".join(chunk_buf)
            chunk_buf.clear()
            chunk_chars = 0
            last_flush = now
            self._channel.send({"type": "stdout_chunk", "id": cell_id, "text": text[-8192:]})

        def _on_stdout(text: str) -> None:
            nonlocal chunk_chars
            chunk_buf.append(text)
            chunk_chars += len(text)
            if "\n" in text or chunk_chars >= 512:
                _flush_chunk()

        try:
            async with self._exec_lock:
                namespace = self._build_namespace()
                return await eval_cell(
                    cell_id=cell_id,
                    code=code,
                    namespace=namespace,
                    base_cwd=self._base_cwd,
                    on_enter=self._active_cell_ids.add,
                    on_exit=self._active_cell_ids.discard,
                    on_stdout=_on_stdout,
                )
        except asyncio.CancelledError:
            _flush_chunk(force=True)
            return self._cell_result(cell_id, False, "", "KeyboardInterrupt: cell execution cancelled\n", None, [])

    def _cell_result(
        self,
        cell_id: str,
        ok: bool,
        stdout: str,
        stderr: str,
        result_repr: str | None,
        images: list[dict[str, str]],
        files: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        from quartz.kernel.exec_cell import result_frame

        return result_frame(
            cell_id=cell_id,
            ok=ok,
            stdout=stdout,
            stderr=stderr,
            result_repr=result_repr,
            images=images,
            files=files or [],
            running=0,
        )

    def list_helpers(self) -> dict[str, Any]:
        if not any(h.source == "builtin" for h in self._loaded_helpers.infos.values()):
            self._loaded_helpers = load_helpers(cwd=self._base_cwd, include_builtin_metadata=True)
        return {
            "helpers": [
                {
                    "name": h.name,
                    "source": h.source,
                    "signature": h.signature,
                    "doc": h.doc,
                    "file_path": h.file_path,
                }
                for h in self._loaded_helpers.infos.values()
            ],
            "warnings": list(self._loaded_helpers.warnings),
        }

    def resolve_host_response(self, loop: asyncio.AbstractEventLoop, msg: dict[str, Any]) -> None:
        self._channel.resolve_response(loop, msg)


def _start_stdin_reader(
    worker: KernelWorker,
    loop: asyncio.AbstractEventLoop,
    exec_queue: asyncio.Queue[dict[str, Any] | None],
) -> None:
    def _reader() -> None:
        try:
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("type") == "host_response":
                    worker.resolve_host_response(loop, msg)
                else:
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(exec_queue.put_nowait, msg)
        finally:
            worker._channel.fail_pending(loop)
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(exec_queue.put_nowait, None)

    threading.Thread(target=_reader, daemon=True).start()


async def _main_oneshot() -> None:
    """Execute a single cell frame from stdin, print exec_result, and exit."""
    worker = KernelWorker(isolate_stdio=True)
    loop = asyncio.get_running_loop()
    exec_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    _start_stdin_reader(worker, loop, exec_queue)

    active_task: asyncio.Task[dict[str, Any]] | None = None

    msg = await exec_queue.get()
    if msg is None or msg.get("type") != "exec":
        return
    worker.configure(
        headless=msg.get("headless"),
        mcp_servers=msg.get("mcp_servers"),
    )
    cell_id = str(msg.get("id") or "cell")
    code = str(msg.get("code") or "")
    active_task = asyncio.create_task(worker._exec_cell(cell_id, code))

    def _sigint_handler(_signum: int, _frame: Any) -> None:
        if active_task is not None and not active_task.done():
            loop.call_soon_threadsafe(active_task.cancel)
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _sigint_handler)
    try:
        result = await active_task
    except KeyboardInterrupt, asyncio.CancelledError:
        result = worker._cell_result(cell_id, False, "", "KeyboardInterrupt: cell execution interrupted\n", None, [])
    worker._channel.send(result)


if __name__ == "__main__":
    asyncio.run(_main_oneshot())
