"""One-shot subprocess transport and host-bridge lifecycle mixin for ``KernelClient``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from quartz.asyncbridge import get_kernel_bridge
from quartz.kernel.base import BaseKernel
from quartz.kernel.host_rpc import HostRpcHandler
from quartz.kernel.types import MAX_TIMEOUT_S, KernelRpcFrame
from quartz.kernel.warm_pool import WarmWorkerPool
from quartz.kernel.zygote import get_shared_zygote, zygote_supported

logger = logging.getLogger(__name__)

# Raised above asyncio's default 64 KiB StreamReader limit so large stdout dumps
# and base64 image/file frames never fail with LimitOverrunError.
_STREAM_READER_LIMIT = 64 * 1024 * 1024


class KernelClientTransport(BaseKernel):
    """Spawns fresh one-shot cell subprocesses and manages the shared host bridge."""

    _active_procs: dict[str, asyncio.subprocess.Process]
    _io_loop: asyncio.AbstractEventLoop | None
    _closed: bool
    _stderr_tail: deque[str]
    _host_mcp_override: bool | None
    _host_rpc: HostRpcHandler
    _interrupted_cells: set[str]
    _warm_pool: WarmWorkerPool

    def _is_wait_closed(self) -> bool:
        return self._closed

    def _host_mcp_enabled(self) -> bool:
        return True if self._host_mcp_override is None else self._host_mcp_override

    def _build_env(self, *, for_worker: bool) -> dict[str, str]:
        env = os.environ.copy()
        if for_worker:
            pkg_root = str(Path(__file__).resolve().parent.parent.parent)
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{pkg_root}{os.pathsep}{existing_pp}" if existing_pp else pkg_root
            if self._host_mcp_enabled():
                env["QUARTZ_HOST_MCP"] = "1"
        return env

    def _build_spawn_cmd_and_env(self) -> tuple[list[str], dict[str, str]]:
        return [sys.executable, "-m", "quartz.kernel.worker"], self._build_env(for_worker=True)

    def _build_bash_spawn_spec(self, _command: str) -> tuple[list[str] | None, dict[str, str]]:
        return None, self._build_env(for_worker=False)

    def _ensure_io_loop(self) -> asyncio.AbstractEventLoop:
        if self._io_loop is not None and self._io_loop.is_running() and not self._io_loop.is_closed():
            return self._io_loop
        try:
            running = asyncio.get_running_loop()
            if running.is_running() and not running.is_closed():
                self._io_loop = running
                return running
        except RuntimeError:
            pass
        self._io_loop = get_kernel_bridge().loop
        return self._io_loop

    @staticmethod
    def _write_stdin_frame(proc: asyncio.subprocess.Process, payload: Mapping[str, Any]) -> None:
        if proc.stdin is None or proc.returncode is not None:
            return
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with contextlib.suppress(OSError, RuntimeError, BrokenPipeError):
            proc.stdin.write(line)

    def _kill_proc_group(
        self,
        proc: asyncio.subprocess.Process,
        sig: int = signal.SIGKILL,
    ) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, sig)
        if sig == signal.SIGKILL:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()

    async def _drain_stderr(
        self, stream: asyncio.StreamReader, tail: deque[str]
    ) -> None:
        try:
            while raw := await stream.readline():
                text = raw.decode("utf-8", errors="replace").rstrip()
                if text:
                    tail.append(text)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("One-shot cell stderr reader ended", exc_info=True)

    async def _read_cell_stdout(
        self,
        proc: asyncio.subprocess.Process,
        stream: asyncio.StreamReader,
        result_fut: asyncio.Future[KernelRpcFrame],
        rpc_tasks: set[asyncio.Task[None]],
    ) -> None:
        def _write(frame: dict[str, Any]) -> None:
            self._write_stdin_frame(proc, frame)

        try:
            while raw := await stream.readline():
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg: KernelRpcFrame = json.loads(line)
                except json.JSONDecodeError:
                    continue
                msg_type = msg.get("type")
                if msg_type == "host_request":
                    task = asyncio.create_task(self._host_rpc.handle_request(msg, _write))
                    rpc_tasks.add(task)
                    task.add_done_callback(rpc_tasks.discard)
                elif msg_type == "host_cancel":
                    self._host_rpc.cancel_request(str(msg.get("id") or ""))
                elif msg_type == "exec_result":
                    if not result_fut.done():
                        result_fut.set_result(msg)
                    return
                else:
                    self._handle_common_proto_message(dict(msg))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("One-shot cell stdout reader ended", exc_info=True)

    async def _wait_for_result(
        self,
        result_fut: asyncio.Future[KernelRpcFrame],
        proc: asyncio.subprocess.Process,
        timeout: float | None,
    ) -> KernelRpcFrame | None:
        if result_fut.done():
            return result_fut.result()
        wait_task = asyncio.create_task(proc.wait())
        try:
            done, _ = await asyncio.wait(
                {result_fut, wait_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if result_fut in done:
                return result_fut.result()
            if wait_task in done:
                with contextlib.suppress(TimeoutError):
                    return await asyncio.wait_for(asyncio.shield(result_fut), timeout=0.2)
            return None
        finally:
            if not wait_task.done():
                wait_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await wait_task

    async def _cleanup_oneshot_proc(
        self,
        cell_id: str,
        proc: asyncio.subprocess.Process,
        rpc_tasks: set[asyncio.Task[None]],
        stdout_task: asyncio.Task[None],
        stderr_task: asyncio.Task[None],
    ) -> None:
        self._active_procs.pop(cell_id, None)
        self._interrupted_cells.discard(cell_id)
        for task in list(rpc_tasks):
            task.cancel()
        if proc.stdin is not None:
            with contextlib.suppress(Exception):
                proc.stdin.close()
        if proc.returncode is None:
            self._kill_proc_group(proc, signal.SIGKILL)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)
        stdout_task.cancel()
        stderr_task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)

    def _format_incomplete_cell(
        self,
        cell_id: str,
        proc: asyncio.subprocess.Process,
        timeout: float | None,
        stderr_tail: deque[str],
    ) -> KernelRpcFrame:
        if cell_id in self._interrupted_cells:
            return {
                "type": "exec_result",
                "id": cell_id,
                "ok": False,
                "stdout": "",
                "stderr": "KeyboardInterrupt: cell execution interrupted\n",
                "result": None,
            }
        if proc.returncode is None:
            self._kill_proc_group(proc, signal.SIGKILL)
            secs = f"{timeout:g}" if isinstance(timeout, (int, float)) else "?"
            nxt = (
                min(max(float(timeout) * 3, 60.0), MAX_TIMEOUT_S)
                if isinstance(timeout, (int, float))
                else 600.0
            )
            hint = (
                f"[hint] Cell timed out after {secs}s and was killed. Decide: re-call with a larger "
                f"timeout (timeout={nxt:g}) if the work just needs longer, split it into smaller cells, "
                "or run long work via bash(..., timeout=...) and poll with wait_job(pid). "
                "Set timeout upfront for known long builds/tests/installs.\n"
            )
            return {
                "type": "exec_result",
                "id": cell_id,
                "ok": False,
                "stdout": "",
                "stderr": f"TimeoutError: cell execution timed out after {secs}s\n{hint}",
                "result": None,
            }
        tail_txt = "\n".join(stderr_tail)
        msg = f"Cell process exited unexpectedly (exit code {proc.returncode})"
        return {"type": "error", "error": f"{msg}:\n{tail_txt}" if tail_txt else msg}

    async def _spawn_oneshot_proc(self) -> Any:
        cmd, env = self._build_spawn_cmd_and_env()
        if zygote_supported() and cmd == [sys.executable, "-m", "quartz.kernel.worker"]:
            pkg_root = str(Path(__file__).resolve().parent.parent.parent)
            try:
                return await get_shared_zygote(pkg_root).spawn(
                    cwd=str(self.cwd),
                    env=env,
                    limit=_STREAM_READER_LIMIT,
                )
            except Exception:
                logger.debug("Zygote spawn failed; falling back to subprocess", exc_info=True)
        return await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.cwd),
            env=env,
            start_new_session=True,
            limit=_STREAM_READER_LIMIT,
        )

    def _warm_spawn_fingerprint(self) -> tuple[Any, ...]:
        env = self._build_env(for_worker=True)
        return (
            str(self.cwd),
            self._host_mcp_enabled(),
            tuple(sorted(env.items())),
        )

    async def _run_oneshot_cell_on_loop(
        self, cell_id: str, code: str, timeout: float | None
    ) -> KernelRpcFrame:
        self._closed = False
        self._interrupted_cells.discard(cell_id)
        proc = await self._warm_pool.acquire()
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        io_loop = asyncio.get_running_loop()
        self._active_procs[cell_id] = proc
        stderr_tail: deque[str] = deque(maxlen=40)
        self._stderr_tail = stderr_tail
        result_fut: asyncio.Future[KernelRpcFrame] = io_loop.create_future()
        rpc_tasks: set[asyncio.Task[None]] = set()
        stdout_task = asyncio.create_task(
            self._read_cell_stdout(proc, proc.stdout, result_fut, rpc_tasks)
        )
        stderr_task = asyncio.create_task(self._drain_stderr(proc.stderr, stderr_tail))
        try:
            mcp_servers = (
                self._host_rpc.list_allowed_mcp_servers() if self._host_mcp_enabled() else None
            )
            self._write_stdin_frame(
                proc,
                {
                    "type": "exec",
                    "id": cell_id,
                    "code": code,
                    "headless": self._headless,
                    "mcp_servers": mcp_servers,
                },
            )
            with contextlib.suppress(OSError, RuntimeError):
                await proc.stdin.drain()
            resp = await self._wait_for_result(result_fut, proc, timeout)
            if resp is not None:
                return resp
            return self._format_incomplete_cell(cell_id, proc, timeout, stderr_tail)
        finally:
            await self._cleanup_oneshot_proc(cell_id, proc, rpc_tasks, stdout_task, stderr_task)

