"""Background shell job tracking, tailing, and status clock for the kernel worker."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import errno
import os
import platform
import re
import signal
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quartz.kernel.helpers._shared import _collapse_cr, _truncate

MAX_OUTPUT_CHARS = 24_000
_SIGINT_BIT = 1 << 1
_STOP_FOREGROUND_GRACE_S = 2.0


_SPILL_DIR_LOCK = threading.Lock()
_SPILL_DIR_CACHE: dict[tuple[str, int], Path] = {}
_SPILL_CLEANUP_DONE: set[Path] = set()

_SYS_PIDFD_OPEN = 434
_PIDFD_ARCHES = frozenset(
    {"x86_64", "amd64", "aarch64", "arm64", "armv7l", "armv8l", "riscv64", "ppc64le", "s390x", "i686", "i386"}
)
_PIDFD_LOCK = threading.Lock()
_PIDFD_SYSCALL_UNAVAILABLE = False
_LIBC_SYSCALL: Any = None


def _get_libc_syscall() -> Any:
    global _LIBC_SYSCALL, _PIDFD_SYSCALL_UNAVAILABLE
    if _LIBC_SYSCALL is not None:
        return _LIBC_SYSCALL
    if _PIDFD_SYSCALL_UNAVAILABLE:
        return None
    with _PIDFD_LOCK:
        if _LIBC_SYSCALL is not None:
            return _LIBC_SYSCALL
        if _PIDFD_SYSCALL_UNAVAILABLE:
            return None
        if sys.platform != "linux" or platform.machine().lower() not in _PIDFD_ARCHES:
            _PIDFD_SYSCALL_UNAVAILABLE = True
            return None
        try:
            import ctypes

            libc = ctypes.CDLL(None, use_errno=True)
            _LIBC_SYSCALL = libc.syscall
            return _LIBC_SYSCALL
        except Exception:
            _PIDFD_SYSCALL_UNAVAILABLE = True
            return None


def _open_pidfd(pid: int) -> int | None:
    """Open a Linux pidfd for ``pid``, using ``os.pidfd_open`` or ``SYS_pidfd_open`` fallback."""
    global _PIDFD_SYSCALL_UNAVAILABLE
    if sys.platform != "linux":
        return None
    native = getattr(os, "pidfd_open", None)
    if callable(native):
        return int(native(pid, 0))
    syscall = _get_libc_syscall()
    if syscall is None:
        return None
    import ctypes

    ctypes.set_errno(0)
    fd = int(syscall(ctypes.c_long(_SYS_PIDFD_OPEN), ctypes.c_int(pid), ctypes.c_uint(0)))
    if fd >= 0:
        return fd
    err = ctypes.get_errno()
    if err == errno.ESRCH:
        raise ProcessLookupError(err, os.strerror(err))
    if err in (errno.ENOSYS, errno.EPERM, errno.EACCES):
        _PIDFD_SYSCALL_UNAVAILABLE = True
        return None
    raise OSError(err, os.strerror(err))


def cleanup_output_spill_dir(spill_dir: Path | None = None, *, max_age_s: float = 86_400) -> int:
    """Delete spill files older than ``max_age_s`` seconds. Returns number removed."""
    target = spill_dir if spill_dir is not None else _output_spill_dir()
    cutoff = time.time() - max_age_s
    removed = 0
    with contextlib.suppress(OSError):
        for old in target.iterdir():
            if old.is_file() and old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
                removed += 1
    return removed


def _output_spill_dir(*, refresh: bool = False) -> Path:
    import tempfile

    tmp_root = tempfile.gettempdir()
    uid = os.getuid() if hasattr(os, "getuid") else -1
    cache_key = (tmp_root, uid)
    if not refresh:
        cached = _SPILL_DIR_CACHE.get(cache_key)
        if cached is not None:
            return cached

    with _SPILL_DIR_LOCK:
        if not refresh:
            cached = _SPILL_DIR_CACHE.get(cache_key)
            if cached is not None:
                return cached
        uid_suffix = f"_{uid}" if uid >= 0 else ""
        spill_dir = Path(tmp_root) / f"quartz_outputs{uid_suffix}"
        if spill_dir.is_symlink():
            spill_dir = Path(tempfile.mkdtemp(prefix="quartz_outputs_"))
        else:
            spill_dir.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                os.chmod(spill_dir, 0o700)
        _SPILL_DIR_CACHE[cache_key] = spill_dir
        should_clean = spill_dir not in _SPILL_CLEANUP_DONE
        if should_clean:
            _SPILL_CLEANUP_DONE.add(spill_dir)

    if should_clean:
        cleanup_output_spill_dir(spill_dir)
    return spill_dir


def _group_members(pgid: int) -> list[int]:
    """Return pids belonging to process group ``pgid``."""
    proc_root = Path("/proc")
    if (proc_root / "self" / "stat").is_file():
        pids: list[int] = []
        with contextlib.suppress(OSError):
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    stat = (entry / "stat").read_text(encoding="ascii", errors="ignore")
                    fields = stat[stat.rfind(")") + 2 :].split(" ")
                    if len(fields) > 2 and int(fields[2]) == pgid:
                        pids.append(int(entry.name))
                except OSError, ValueError:
                    continue
        return pids
    return []


def _is_background_job(pid: int) -> bool:
    """True when ``pid`` ignores SIGINT (shell async jobs ``cmd &`` keep SigIgn across exec)."""
    try:
        status = Path(f"/proc/{pid}/status").read_text(encoding="ascii", errors="ignore")
    except OSError:
        return False
    m = re.search(r"SigIgn:\s*([0-9a-fA-F]+)", status)
    if not m:
        return False
    return (int(m.group(1), 16) & _SIGINT_BIT) != 0


def _safe_kill(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.kill(pid, sig)


def spill_or_truncate(text: str, limit: int, kind: str, cell_id: str) -> str:
    """Return text if within limit, otherwise spill full text to disk and truncate inline."""
    if len(text) <= limit:
        return text
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", cell_id or "cell")
    spill_dir = _output_spill_dir()
    spill_path = spill_dir / f"{safe_id}_{kind}.txt"
    try:
        spill_path.write_text(text, encoding="utf-8")
    except FileNotFoundError:
        spill_dir = _output_spill_dir(refresh=True)
        spill_path = spill_dir / f"{safe_id}_{kind}.txt"
        spill_path.write_text(text, encoding="utf-8")
    return _truncate(text, limit, full_path=str(spill_path))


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
        """A finished result is never running."""
        return False


class BashHandle:
    """Handle to a background shell command running in its own process group.

    Stdout and stderr go directly to a file on disk (oppi-style) instead of a
    raw pipe: a background child started with ``cmd &`` / ``nohup`` cannot
    block command exit waiting for pipe EOF and cannot die of SIGPIPE when
    the call finishes. On timeout only foreground members of the process group
    are stopped (processes ignoring SIGINT survive).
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
        self.dropped_lines = 0
        self._start_time = time.monotonic()
        self._started_wall = time.time()
        self._result: BashResult | None = None
        self._awaited = False
        self._timed_out = False
        self._max_output_bytes = max(0, int(max_output_bytes)) if max_output_bytes is not None else None
        self._owns_output_file = False

        if output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            self._output_path: Path = output_path
        else:
            spill_dir = _output_spill_dir()
            nonce = os.urandom(4).hex()
            self._output_path = spill_dir / f"bash-{os.getpid()}-{nonce}.log"
            self._owns_output_file = True

        spawn_cmd: str | list[str] = argv if argv is not None else command
        use_shell = argv is None
        import subprocess

        open_flags = (
            os.O_WRONLY | os.O_CREAT | os.O_APPEND if output_path is not None else os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        )
        try:
            out_fd = os.open(self._output_path, open_flags, 0o600)
        except FileNotFoundError:
            if output_path is not None:
                raise
            spill_dir = _output_spill_dir(refresh=True)
            self._output_path = spill_dir / self._output_path.name
            out_fd = os.open(self._output_path, open_flags, 0o600)
        try:
            self._proc = subprocess.Popen(
                spawn_cmd,
                shell=use_shell,
                stdout=out_fd,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                cwd=str(cwd) if cwd is not None else os.getcwd(),
                env=env if env is not None else os.environ.copy(),
            )
        finally:
            with contextlib.suppress(OSError):
                os.close(out_fd)
        self.pid = self._proc.pid
        self._task = asyncio.create_task(self._monitor())
        self._escalate_task: asyncio.Task[None] | None = None

    @property
    def output_path(self) -> Path:
        return self._output_path

    @property
    def running(self) -> bool:
        return self._result is None

    @property
    def exit_code(self) -> int:
        """Return exit code if finished, or raise a clear `await` hint while running."""
        if self._result is None:
            raise RuntimeError("Command still running; use `await handle` to wait for BashResult")
        return self._result.exit_code

    def _read_snapshot(self, *, max_bytes: int | None = None) -> str:
        """Read bytes written so far to ``_output_path`` without blocking on open writers."""
        limit = self.MAX_BUFFER_BYTES if max_bytes is None else max_bytes
        try:
            st = self._output_path.stat()
            size = st.st_size
            if size <= 0:
                return ""
            with self._output_path.open("rb") as fh:
                if size <= limit:
                    data = fh.read(size)
                    text = data.decode("utf-8", errors="replace")
                    return _collapse_cr(text)
                head_bytes = limit // 3
                tail_bytes = limit - head_bytes
                head = fh.read(head_bytes).decode("utf-8", errors="replace")
                fh.seek(max(0, size - tail_bytes))
                tail = fh.read(tail_bytes).decode("utf-8", errors="replace")
                self.dropped_lines = max(self.dropped_lines, 1)
                omitted = size - head_bytes - tail_bytes
                return (
                    f"{_collapse_cr(head)}\n"
                    f"... [{omitted:,} bytes truncated; full output saved to {self._output_path}; use read()/rg() to inspect] ...\n"
                    f"{_collapse_cr(tail)}"
                )
        except OSError:
            return ""

    def _cap_output_file(self, cap: int) -> None:
        """Trim an explicit output log file to ``cap`` bytes with a notice line."""
        with contextlib.suppress(OSError):
            st = self._output_path.stat()
            if st.st_size <= cap:
                return
            with self._output_path.open("r+b") as fh:
                fh.truncate(cap)
                fh.seek(cap)
                fh.write(f"\n... [output log capped at {cap:,} bytes; further output suppressed]\n".encode())

    def output(self) -> str:
        if self._result is not None:
            return self._result.output
        return self._read_snapshot()

    def tail(self, n: int = 50) -> str:
        if n <= 0:
            return ""
        if self._result is not None:
            return "".join(self._result.output.splitlines(keepends=True)[-n:])
        try:
            with self._output_path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                pos = fh.tell()
                if pos <= 0:
                    return ""
                chunks: list[bytes] = []
                newlines = 0
                bytes_read = 0
                while pos > 0 and newlines <= n and bytes_read < self.MAX_BUFFER_BYTES:
                    read_size = min(self._READ_CHUNK, pos)
                    pos -= read_size
                    fh.seek(pos)
                    chunk = fh.read(read_size)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    bytes_read += len(chunk)
                    newlines += chunk.count(b"\n")
        except OSError:
            return ""
        if not chunks:
            return ""
        raw = b"".join(reversed(chunks))
        text = _collapse_cr(raw.decode("utf-8", errors="replace"))
        return "".join(text.splitlines(keepends=True)[-n:])

    def poll(self) -> BashResult | None:
        return self._result

    def _signal_targets(self, sig: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(self.pid, sig)

    async def _stop_foreground(self, grace: float = _STOP_FOREGROUND_GRACE_S) -> None:
        """Stop foreground command on timeout while leaving `&`/`nohup` daemons alive (oppi-style)."""
        self._signal_targets(signal.SIGINT)
        deadline = time.monotonic() + max(0.0, grace)
        while self._proc.poll() is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        members = _group_members(self.pid)
        if members:
            for member_pid in members:
                if not _is_background_job(member_pid):
                    _safe_kill(member_pid, signal.SIGKILL)
        elif self._proc.poll() is None:
            # Non-/proc fallback: ensure the shell itself does not hang forever.
            self._signal_targets(signal.SIGKILL)
        _safe_kill(self.pid, signal.SIGKILL)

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

    async def _wait_exit_pidfd(self, pidfd: int) -> int:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        registered = False

        def _cleanup() -> None:
            nonlocal registered
            if registered:
                with contextlib.suppress(Exception):
                    loop.remove_reader(pidfd)
                registered = False

        def _on_exit() -> None:
            _cleanup()
            if not fut.done():
                fut.set_result(None)

        try:
            loop.add_reader(pidfd, _on_exit)
            registered = True
            code = self._proc.poll()
            if code is not None:
                return code
            await fut
        finally:
            _cleanup()
            with contextlib.suppress(OSError):
                os.close(pidfd)
        code = self._proc.poll()
        if code is not None:
            return code
        return await asyncio.to_thread(self._proc.wait)

    async def _wait_exit(self) -> int:
        code = self._proc.poll()
        if code is not None:
            return code
        if sys.platform == "linux":
            try:
                pidfd = _open_pidfd(self._proc.pid)
            except ProcessLookupError, ChildProcessError:
                code = self._proc.poll()
                if code is not None:
                    return code
            except OSError:
                pidfd = None
            if pidfd is not None:
                try:
                    return await self._wait_exit_pidfd(pidfd)
                except NotImplementedError, OSError, ValueError:
                    code = self._proc.poll()
                    if code is not None:
                        return code
        return await asyncio.to_thread(self._proc.wait)

    async def _monitor(self) -> BashResult:
        exit_code = -1
        waiter = asyncio.create_task(self._wait_exit())
        try:
            try:
                if self._timeout is not None:
                    exit_code = await asyncio.wait_for(asyncio.shield(waiter), timeout=self._timeout)
                else:
                    exit_code = await waiter
            except TimeoutError:
                self._timed_out = True
                await self._stop_foreground(grace=_STOP_FOREGROUND_GRACE_S)
                with contextlib.suppress(TimeoutError):
                    exit_code = await asyncio.wait_for(asyncio.shield(waiter), timeout=1.0)
        finally:
            if not waiter.done():
                waiter.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await waiter
            if self._escalate_task is not None and not self._escalate_task.done():
                self._escalate_task.cancel()
            if not self._owns_output_file and self._max_output_bytes is not None:
                self._cap_output_file(self._max_output_bytes)
            out_text = self._read_snapshot()
            self._result = BashResult(
                exit_code=exit_code,
                output=out_text,
                duration=round(time.monotonic() - self._start_time, 3),
                timed_out=self._timed_out,
                pid=self.pid,
            )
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
