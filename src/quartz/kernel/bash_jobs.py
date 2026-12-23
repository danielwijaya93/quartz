"""Background shell job tracking, tailing, and status clock for the kernel worker."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import dataclasses
import os
import re
import signal
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quartz.kernel.helpers import _truncate

MAX_OUTPUT_CHARS = 24_000


def spill_or_truncate(text: str, limit: int, kind: str, cell_id: str) -> str:
    """Return text if within limit, otherwise spill full text to disk and truncate inline."""
    if len(text) <= limit:
        return text
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", cell_id or "cell")
    import tempfile

    uid_suffix = f"_{os.getuid()}" if hasattr(os, "getuid") else ""
    spill_dir = Path(tempfile.gettempdir()) / f"quartz_outputs{uid_suffix}"
    if spill_dir.is_symlink():
        spill_dir = Path(tempfile.mkdtemp(prefix="quartz_outputs_"))
    else:
        spill_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(spill_dir, 0o700)
    # Prune stale spill files (> 24h old) so /tmp/quartz_outputs stays bounded.
    cutoff = time.time() - 86_400
    with contextlib.suppress(OSError):
        for old in spill_dir.iterdir():
            if old.is_file() and old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
    spill_path = spill_dir / f"{safe_id}_{kind}.txt"
    spill_path.write_text(text, encoding="utf-8")
    return (
        f"{_truncate(text, limit)}\n"
        f"[full {kind} ({len(text):,} chars) saved to {spill_path}; use read()/rg() to inspect]"
    )


@dataclasses.dataclass
class BashResult:
    exit_code: int
    output: str
    duration: float
    timed_out: bool = False
    pid: int | None = None

    @property
    def returncode(self) -> int:
        """Alias for `exit_code` matching `subprocess.CompletedProcess`."""
        return self.exit_code

    @property
    def running(self) -> bool:
        """A finished result never runs; mirrors BashHandle so `await bash(...)` misuse stays harmless."""
        return False


class BashHandle:
    """Handle to a background shell command running in its own process group.

    The child is spawned synchronously (so `.pid` is available immediately) and its
    output is drained by an asyncio task over a non-blocking pipe: zero OS threads.
    """

    MAX_LINES = 20_000
    MAX_BUFFER_BYTES = 4 * 1024 * 1024
    _READ_CHUNK = 65_536
    _MAX_PARTIAL_CHARS = 65_536
    MAX_OUTPUT_LOG_BYTES = 25 * 1024 * 1024

    def __init__(
        self,
        command: str,
        timeout: float | None,
        started_cell_id: str | None,
        on_done_callback: Callable[[BashHandle], None],
        *,
        argv: list[str] | None = None,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        is_worker: bool = False,
        output_path: Path | None = None,
        max_output_bytes: int | None = MAX_OUTPUT_LOG_BYTES,
    ) -> None:
        self.command = command
        self.cwd = str(cwd) if cwd is not None else ""
        self.is_worker = is_worker
        self._timeout = timeout
        self._started_cell_id = started_cell_id
        self._on_done_callback = on_done_callback
        self._lines: deque[str] = deque(maxlen=self.MAX_LINES)
        self._buffer_bytes = 0
        self.dropped_lines = 0
        self._partial = ""
        self._start_time = time.monotonic()
        self._started_wall = time.time()
        self._result: BashResult | None = None
        self._awaited = False
        self._timed_out = False
        self._max_output_bytes = max(0, int(max_output_bytes)) if max_output_bytes is not None else None
        self._output_bytes_written = 0
        self._output_sink = output_path.open("ab") if output_path is not None else None

        spawn_cmd: str | list[str] = argv if argv is not None else command
        use_shell = argv is None
        import subprocess

        try:
            self._proc = subprocess.Popen(
                spawn_cmd,
                shell=use_shell,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                cwd=str(cwd) if cwd is not None else os.getcwd(),
                env=env if env is not None else os.environ.copy(),
            )
        except BaseException:
            if self._output_sink is not None:
                with contextlib.suppress(OSError):
                    self._output_sink.close()
                self._output_sink = None
            raise
        self.pid = self._proc.pid
        self._task = asyncio.create_task(self._monitor())
        self._escalate_task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._result is None

    @property
    def exit_code(self) -> int:
        """Return exit code if finished, or raise a clear `await` hint while running."""
        if self._result is None:
            raise RuntimeError("Command still running; use `await handle` to wait for BashResult")
        return self._result.exit_code

    def output(self) -> str:
        if self._result is not None:
            return self._result.output
        return "".join(self._lines) + self._partial

    def tail(self, n: int = 50) -> str:
        if n <= 0:
            return ""
        if self._result is not None:
            return "".join(self._result.output.splitlines(keepends=True)[-n:])
        return "".join(list(self._lines)[-n:])

    def poll(self) -> BashResult | None:
        return self._result

    def _signal_targets(self, sig: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(self.pid, sig)

    def kill(self, sig: int = signal.SIGTERM, grace: float = 5.0) -> None:
        """Send `sig` to the process group, escalating to SIGKILL."""
        if not self.running:
            return
        self._signal_targets(sig)
        if self._escalate_task is not None and not self._escalate_task.done():
            self._escalate_task.cancel()
            self._escalate_task = None
        if sig != signal.SIGKILL and grace > 0:
            loop = self._task.get_loop()
            if not loop.is_closed():
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    running_loop = None
                if running_loop is loop:
                    self._escalate_task = loop.create_task(self._escalate_kill(grace))
                else:

                    def _schedule() -> None:
                        if self.running:
                            self._escalate_task = loop.create_task(self._escalate_kill(grace))

                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(_schedule)

    async def _escalate_kill(self, grace: float) -> None:
        await asyncio.sleep(grace)
        if self.running:
            self._signal_targets(signal.SIGKILL)

    def _append_line(self, line: str) -> None:
        line_bytes = len(line.encode("utf-8", errors="ignore"))
        if self._lines.maxlen is not None and len(self._lines) == self._lines.maxlen:
            evicted = self._lines.popleft()
            self._buffer_bytes -= len(evicted.encode("utf-8", errors="ignore"))
            self.dropped_lines += 1
        while self._lines and self._buffer_bytes + line_bytes > self.MAX_BUFFER_BYTES:
            evicted = self._lines.popleft()
            self._buffer_bytes -= len(evicted.encode("utf-8", errors="ignore"))
            self.dropped_lines += 1
        self._lines.append(line)
        self._buffer_bytes += line_bytes

    def _write_output_sink(self, text: str) -> None:
        sink = self._output_sink
        if sink is None or not text:
            return
        data = text.encode("utf-8", errors="replace")
        cap = self._max_output_bytes
        try:
            if cap is not None and self._output_bytes_written + len(data) > cap:
                remaining = max(0, cap - self._output_bytes_written)
                if remaining > 0:
                    sink.write(data[:remaining])
                    self._output_bytes_written += remaining
                notice = f"\n... [output log capped at {cap:,} bytes; further output suppressed]\n"
                sink.write(notice.encode("utf-8"))
                sink.flush()
                sink.close()
                self._output_sink = None
                return
            sink.write(data)
            sink.flush()
            self._output_bytes_written += len(data)
        except OSError:
            pass

    def _feed(self, text: str) -> None:
        """Split decoded text into complete newline-delimited lines, keeping any trailing partial."""
        if self._output_sink is not None:
            self._write_output_sink(text)
        buf = (self._partial + text).replace("\r\n", "\n")
        self._partial = ""
        parts = buf.split("\n")
        for line in parts[:-1]:
            if "\r" in line:
                line = line.rsplit("\r", 1)[-1]
            self._append_line(line + "\n")
        tail = parts[-1]
        if tail:
            if "\r" in tail:
                tail = tail.rsplit("\r", 1)[-1]
            if len(tail) > self._MAX_PARTIAL_CHARS:
                self._append_line(tail[: self._MAX_PARTIAL_CHARS] + "\n")
                tail = tail[self._MAX_PARTIAL_CHARS :]
            self._partial = tail

    def _flush_partial(self) -> None:
        if self._partial:
            self._append_line(self._partial)
            self._partial = ""

    async def _drain_output(self) -> int:
        """Read the child's merged stdout/stderr until EOF, then reap it."""
        assert self._proc.stdout is not None
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=self._READ_CHUNK * 2)
        transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), self._proc.stdout)
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while chunk := await reader.read(self._READ_CHUNK):
                self._feed(decoder.decode(chunk))
            self._feed(decoder.decode(b"", final=True))
            self._flush_partial()
        finally:
            transport.close()
        code = self._proc.poll()
        if code is None:
            code = await asyncio.to_thread(self._proc.wait)
        return code

    async def _monitor(self) -> BashResult:
        exit_code = -1
        waiter = asyncio.create_task(self._drain_output())
        try:
            try:
                if self._timeout is not None:
                    exit_code = await asyncio.wait_for(asyncio.shield(waiter), timeout=self._timeout)
                else:
                    exit_code = await waiter
            except TimeoutError:
                self._timed_out = True
                self.kill(signal.SIGTERM, grace=3.0)
                try:
                    exit_code = await asyncio.wait_for(asyncio.shield(waiter), timeout=5.0)
                except TimeoutError:
                    self.kill(signal.SIGKILL, grace=0.0)
                    with contextlib.suppress(TimeoutError):
                        exit_code = await asyncio.wait_for(asyncio.shield(waiter), timeout=1.0)
        finally:
            if not waiter.done():
                waiter.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await waiter
            if self._escalate_task is not None and not self._escalate_task.done():
                self._escalate_task.cancel()
            if self._output_sink is not None:
                with contextlib.suppress(OSError):
                    self._output_sink.close()
                self._output_sink = None
            self._flush_partial()
            self._result = BashResult(
                exit_code=exit_code,
                output="".join(self._lines),
                duration=round(time.monotonic() - self._start_time, 3),
                timed_out=self._timed_out,
                pid=self.pid,
            )
            self._lines.clear()
            self._buffer_bytes = 0
            try:
                self._on_done_callback(self)
            except Exception:
                import logging

                logging.getLogger(__name__).debug("Bash done callback failed", exc_info=True)
        return self._result

    def __await__(self) -> Any:
        self._awaited = True
        return asyncio.shield(self._task).__await__()

    def __repr__(self) -> str:
        status = "running" if self.running or self._result is None else f"exit={self._result.exit_code}"
        return f"<BashHandle pid={self.pid} {status} command={self.command!r}>"


class RemoteBashHandle:
    """Proxy handle to a host-managed background bash job inside a stateless cell."""

    def __init__(
        self,
        *,
        pid: int,
        command: str,
        rpc_sync: Callable[[str, dict[str, Any], float | None], dict[str, Any]],
        rpc_async: Callable[[str, dict[str, Any], float | None], Any],
    ) -> None:
        self.pid = pid
        self.command = command
        self._rpc_sync = rpc_sync
        self._rpc_async = rpc_async
        self._result: BashResult | None = None
        self.dropped_lines: int = 0

    @staticmethod
    def _to_result(data: dict[str, Any], default_pid: int | None = None) -> BashResult:
        raw_pid = data.get("pid")
        return BashResult(
            exit_code=int(data.get("exit_code", -1)),
            output=str(data.get("output", "")),
            duration=float(data.get("duration", 0.0)),
            pid=int(raw_pid) if raw_pid else default_pid,
            timed_out=bool(data.get("timed_out", False)),
        )

    def poll(self) -> BashResult | None:
        if self._result is not None:
            return self._result
        resp = self._rpc_sync("bash.poll", {"pid": self.pid}, 15.0)
        if isinstance(resp, dict) and "dropped_lines" in resp:
            self.dropped_lines = int(resp["dropped_lines"])
        res = resp.get("result") if isinstance(resp, dict) else None
        if isinstance(res, dict):
            self._result = self._to_result(res, default_pid=self.pid)
        return self._result

    @property
    def running(self) -> bool:
        return self.poll() is None

    @property
    def exit_code(self) -> int:
        res = self.poll()
        if res is None:
            raise RuntimeError("Command still running; use `await handle` to wait for BashResult")
        return res.exit_code

    def output(self) -> str:
        if self._result is not None:
            return self._result.output
        resp = self._rpc_sync("bash.output", {"pid": self.pid}, 15.0)
        return str(resp.get("output", "")) if isinstance(resp, dict) else ""

    def tail(self, n: int = 50) -> str:
        if n <= 0:
            return ""
        if self._result is not None:
            return "".join(self._result.output.splitlines(keepends=True)[-n:])
        resp = self._rpc_sync("bash.tail", {"pid": self.pid, "n": n}, 15.0)
        return str(resp.get("tail", "")) if isinstance(resp, dict) else ""

    def kill(self, sig: int = signal.SIGTERM, grace: float = 5.0) -> None:
        if self._result is not None:
            return
        self._rpc_sync("bash.kill", {"pid": self.pid, "sig": int(sig), "grace": float(grace)}, 15.0)

    async def _wait(self) -> BashResult:
        if self._result is not None:
            return self._result
        resp = await self._rpc_async("bash.wait", {"pid": self.pid}, None)
        if not isinstance(resp, dict):
            raise RuntimeError("Invalid bash.wait response from host")
        if "dropped_lines" in resp:
            self.dropped_lines = int(resp["dropped_lines"])
        self._result = self._to_result(resp, default_pid=self.pid)
        return self._result

    def __await__(self) -> Any:
        return self._wait().__await__()

    def __repr__(self) -> str:
        status = "running" if self._result is None else f"exit={self._result.exit_code}"
        return f"<BashHandle pid={self.pid} {status} command={self.command!r}>"
