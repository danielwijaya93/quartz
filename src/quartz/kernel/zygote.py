"""Linux fork-zygote worker server and client for ~1-2 ms isolated Python cells.

A single-threaded, zero-asyncio zygote subprocess pre-imports ``quartz.kernel.worker``
and stdlib dependencies once. Each cell request passes four pipe FDs (stdin, stdout,
stderr, exit-status) over a Unix domain socket via ``SCM_RIGHTS``; the zygote calls
``os.fork()``, giving every cell a fresh OS process and process group (``os.setsid``)
without paying CPython's ~140 ms cold-start import tax.
"""

from __future__ import annotations

import array
import asyncio
import atexit
import contextlib
import errno
import importlib
import json
import logging
import os
import selectors
import signal
import socket
import struct
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_SCM_RIGHTS_SUPPORTED = (
    sys.platform.startswith("linux")
    and hasattr(os, "fork")
    and hasattr(socket, "AF_UNIX")
    and hasattr(socket, "SCM_RIGHTS")
)
_FD_COUNT = 4  # stdin_r, stdout_w, stderr_w, status_w
_MAX_CTRL_BYTES = 1024 * 1024
_FRAME_HEADER = struct.Struct("!I")
_SANDBOX_BLOCKED_ERRNOS = frozenset({errno.EPERM, errno.EACCES, errno.EAFNOSUPPORT, errno.ENOSYS})


def zygote_supported() -> bool:
    """Return True if the fork-zygote fast path is available and enabled."""
    return _SCM_RIGHTS_SUPPORTED and os.environ.get("QUARTZ_NO_ZYGOTE") != "1"


def _close_fds(*fds: int) -> None:
    for fd in fds:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)


class _WriteProtocol(asyncio.streams.FlowControlMixin):
    """Minimal write-only protocol backing a pipe ``asyncio.StreamWriter``."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(loop=loop)


class ZygoteProcess:
    """``asyncio.subprocess.Process``-compatible handle for a zygote-forked cell."""

    def __init__(
        self,
        *,
        pid: int,
        stdin: asyncio.StreamWriter,
        stdout: asyncio.StreamReader,
        stderr: asyncio.StreamReader,
        status_fd: int,
        loop: asyncio.AbstractEventLoop,
        transports: tuple[asyncio.BaseTransport, ...] = (),
        on_exit: Callable[[], None] | None = None,
    ) -> None:
        self.pid = pid
        self.stdin: asyncio.StreamWriter | None = stdin
        self.stdout: asyncio.StreamReader | None = stdout
        self.stderr: asyncio.StreamReader | None = stderr
        self.returncode: int | None = None
        self._loop = loop
        self._status_fd = status_fd
        self._status_buf = bytearray()
        self._transports = list(transports)
        self._on_exit = on_exit
        self._exit_fut: asyncio.Future[int] = loop.create_future()
        loop.add_reader(status_fd, self._on_status_readable)

    def _on_status_readable(self) -> None:
        try:
            chunk = os.read(self._status_fd, 4 - len(self._status_buf))
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        if chunk:
            self._status_buf.extend(chunk)
            if len(self._status_buf) < 4:
                return
            rc = struct.unpack("!i", bytes(self._status_buf[:4]))[0]
        else:
            rc = -9 if not self._status_buf else 0
        self._finish(rc)

    def _finish(self, returncode: int) -> None:
        if self._status_fd >= 0:
            with contextlib.suppress(Exception):
                self._loop.remove_reader(self._status_fd)
            _close_fds(self._status_fd)
            self._status_fd = -1
        if self.returncode is None:
            self.returncode = returncode
        on_exit, self._on_exit = self._on_exit, None
        if on_exit is not None:
            with contextlib.suppress(Exception):
                on_exit()
        if not self._exit_fut.done():
            self._exit_fut.set_result(self.returncode)

    def send_signal(self, sig: int) -> None:
        if self.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(self.pid, sig)

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)

    async def wait(self) -> int:
        if self.returncode is not None:
            return self.returncode
        return await asyncio.shield(self._exit_fut)


class ZygoteClient:
    """Thread-safe host client managing a single pre-imported zygote subprocess."""

    def __init__(self, *, pkg_root: str) -> None:
        self._pkg_root = pkg_root
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._sock: socket.socket | None = None
        self._base_env: dict[str, str] | None = None
        self._last_env_ref: dict[str, str] | None = None
        self._last_env_delta: dict[str, Any] = {}
        self._closed = False
        self._unavailable = False
        self._active_children = 0

    def _on_child_exit(self) -> None:
        with self._lock:
            self._active_children = max(0, self._active_children - 1)

    @property
    def unavailable(self) -> bool:
        """True once AF_UNIX/SCM_RIGHTS is detected as blocked (e.g., seccomp sandbox)."""
        return self._unavailable

    def _ensure_started_locked(self) -> socket.socket:
        if self._unavailable:
            raise PermissionError("Zygote AF_UNIX socket is unavailable in this environment")
        if self._sock is not None and self._proc is not None and self._proc.poll() is None:
            return self._sock
        self._shutdown_locked()
        try:
            parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        except OSError as exc:
            if exc.errno in _SANDBOX_BLOCKED_ERRNOS:
                self._unavailable = True
            raise
        os.set_inheritable(child_sock.fileno(), True)
        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{self._pkg_root}{os.pathsep}{existing_pp}" if existing_pp else self._pkg_root
        try:
            proc = subprocess.Popen(
                [sys.executable, "-m", "quartz.kernel.zygote", str(child_sock.fileno())],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                pass_fds=(child_sock.fileno(),),
                env=env,
                start_new_session=True,
            )
        except Exception:
            parent_sock.close()
            child_sock.close()
            raise
        child_sock.close()
        parent_sock.settimeout(10.0)
        try:
            ready = _recv_line(parent_sock)
            if ready != b"READY":
                raise RuntimeError(f"Zygote failed readiness handshake: {ready!r}")
        except Exception:
            parent_sock.close()
            with contextlib.suppress(OSError):
                proc.kill()
                proc.wait(timeout=1.0)
            raise
        self._proc = proc
        self._sock = parent_sock
        self._base_env = env
        self._last_env_ref = None
        self._last_env_delta = {}
        self._closed = False
        return parent_sock

    def _encode_fork_frame(self, *, cwd: str, env: dict[str, str]) -> bytes:
        req: dict[str, Any] = {"cwd": cwd}
        base_env = self._base_env
        if base_env is not None:
            if env is self._last_env_ref:
                delta = self._last_env_delta
            elif env == base_env:
                delta = {}
                self._last_env_ref = env
                self._last_env_delta = delta
            else:
                env_set = {k: v for k, v in env.items() if base_env.get(k) != v}
                env_del = [k for k in base_env if k not in env]
                delta = {}
                if env_set:
                    delta["env_set"] = env_set
                if env_del:
                    delta["env_del"] = env_del
                self._last_env_ref = env
                self._last_env_delta = delta
            if delta:
                req.update(delta)
        else:
            req["env"] = env
        body = json.dumps(req, ensure_ascii=False).encode("utf-8")
        return _FRAME_HEADER.pack(len(body)) + body

    def _request_fork(
        self,
        *,
        cwd: str,
        env: dict[str, str],
        pass_fds: tuple[int, int, int, int],
    ) -> int:
        cmsg = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", pass_fds))]
        with self._lock:
            if self._closed:
                raise RuntimeError("ZygoteClient is closed")
            for attempt in range(2):
                sock = self._ensure_started_locked()
                payload = self._encode_fork_frame(cwd=cwd, env=env)
                try:
                    sent = sock.sendmsg([payload], cmsg)
                    if sent < len(payload):
                        sock.sendall(payload[sent:])
                    raw = _recv_line(sock)
                    resp = json.loads(raw.decode("utf-8"))
                    if "pid" not in resp:
                        raise RuntimeError(f"Zygote fork error: {resp}")
                    return int(resp["pid"])
                except OSError as exc:
                    if exc.errno in _SANDBOX_BLOCKED_ERRNOS:
                        self._shutdown_locked()
                        self._unavailable = True
                        raise
                    is_conn_lost = isinstance(exc, (BrokenPipeError, ConnectionResetError))
                    if (
                        not is_conn_lost
                        and self._active_children > 0
                        and self._proc is not None
                        and self._proc.poll() is None
                    ):
                        raise
                    self._shutdown_locked()
                    if attempt == 1:
                        raise
                except Exception as exc:
                    is_corrupt = isinstance(exc, (EOFError, json.JSONDecodeError, ValueError))
                    if (
                        not is_corrupt
                        and self._active_children > 0
                        and self._proc is not None
                        and self._proc.poll() is None
                    ):
                        raise
                    self._shutdown_locked()
                    if attempt == 1:
                        raise
        raise RuntimeError("Unreachable")

    async def spawn(
        self,
        *,
        cwd: str,
        env: dict[str, str],
        limit: int,
    ) -> ZygoteProcess:
        """Fork a fresh isolated cell process and bind its pipes to the running loop."""
        loop = asyncio.get_running_loop()
        stdin_r, stdin_w = os.pipe()
        stdout_r, stdout_w = os.pipe()
        stderr_r, stderr_w = os.pipe()
        status_r, status_w = os.pipe()
        try:
            pid = await asyncio.to_thread(
                self._request_fork,
                cwd=cwd,
                env=env,
                pass_fds=(stdin_r, stdout_w, stderr_w, status_w),
            )
        except Exception:
            _close_fds(stdin_r, stdin_w, stdout_r, stdout_w, stderr_r, stderr_w, status_r, status_w)
            raise
        _close_fds(stdin_r, stdout_w, stderr_w, status_w)
        created_transports: list[asyncio.BaseTransport] = []
        with self._lock:
            self._active_children += 1
        try:
            os.set_blocking(status_r, False)
            stdout_reader = asyncio.StreamReader(limit=limit, loop=loop)
            stderr_reader = asyncio.StreamReader(limit=limit, loop=loop)
            out_tr, _ = await loop.connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(stdout_reader, loop=loop),
                os.fdopen(stdout_r, "rb", 0),
            )
            stdout_r = -1
            created_transports.append(out_tr)
            err_tr, _ = await loop.connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(stderr_reader, loop=loop),
                os.fdopen(stderr_r, "rb", 0),
            )
            stderr_r = -1
            created_transports.append(err_tr)
            write_proto = _WriteProtocol(loop)
            write_transport, _ = await loop.connect_write_pipe(
                lambda: write_proto,
                os.fdopen(stdin_w, "wb", 0),
            )
            stdin_w = -1
            created_transports.append(write_transport)
            stdin_writer = asyncio.StreamWriter(write_transport, write_proto, None, loop)
            proc = ZygoteProcess(
                pid=pid,
                stdin=stdin_writer,
                stdout=stdout_reader,
                stderr=stderr_reader,
                status_fd=status_r,
                loop=loop,
                transports=tuple(created_transports),
                on_exit=self._on_child_exit,
            )
            status_r = -1
            return proc
        except Exception:
            self._on_child_exit()
            for tr in created_transports:
                with contextlib.suppress(Exception):
                    tr.close()
            _close_fds(stdin_w, stdout_r, stderr_r, status_r)
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    os.kill(pid, signal.SIGKILL)
            except PermissionError, OSError:
                pass
            raise

    def _shutdown_locked(self) -> None:
        sock = self._sock
        proc = self._proc
        self._sock = None
        self._proc = None
        self._base_env = None
        self._last_env_ref = None
        self._last_env_delta = {}
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    proc.kill()
                    proc.wait(timeout=0.5)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._shutdown_locked()


_SHARED_LOCK = threading.Lock()
_SHARED_CLIENTS: dict[str, ZygoteClient] = {}


def get_shared_zygote(pkg_root: str) -> ZygoteClient:
    """Return a process-wide ``ZygoteClient`` for *pkg_root*, cleaned up at exit."""
    with _SHARED_LOCK:
        client = _SHARED_CLIENTS.get(pkg_root)
        if client is None:
            client = ZygoteClient(pkg_root=pkg_root)
            _SHARED_CLIENTS[pkg_root] = client
        return client


def close_shared_zygotes() -> None:
    """Shut down all shared fork-zygote workers; new ones spawn transparently on demand."""
    with _SHARED_LOCK:
        clients = list(_SHARED_CLIENTS.values())
        _SHARED_CLIENTS.clear()
    for client in clients:
        client.close()


_close_all_shared_zygotes = close_shared_zygotes

atexit.register(_close_all_shared_zygotes)


def _recv_line(sock: socket.socket) -> bytes:
    buf = bytearray()
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            if buf:
                return bytes(buf)
            raise EOFError("Zygote socket closed")
        buf.extend(chunk)
        nl = buf.find(b"\n")
        if nl != -1:
            return bytes(buf[:nl])
        if len(buf) > _MAX_CTRL_BYTES:
            raise ValueError("Zygote control frame exceeded limit")


def _recv_exact(sock: socket.socket, n: int, initial: bytes = b"") -> bytes:
    if len(initial) >= n:
        return initial
    buf = bytearray(initial)
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("Zygote socket closed mid-frame")
        buf.extend(chunk)
    return bytes(buf)


def _recv_fork_request(sock: socket.socket) -> tuple[dict[str, Any], list[int]] | None:
    fds = array.array("i")
    header, ancdata, _flags, _addr = sock.recvmsg(_FRAME_HEADER.size, socket.CMSG_SPACE(_FD_COUNT * fds.itemsize))
    if not header:
        return None
    for cmsg_level, cmsg_type, cmsg_data in ancdata:
        if cmsg_level == socket.SOL_SOCKET and cmsg_type == socket.SCM_RIGHTS:
            fds.frombytes(cmsg_data[: len(cmsg_data) - (len(cmsg_data) % fds.itemsize)])
    fd_list = list(fds)
    try:
        if len(header) < _FRAME_HEADER.size:
            header = _recv_exact(sock, _FRAME_HEADER.size, header)
        (length,) = _FRAME_HEADER.unpack(header)
        if length <= 0 or length > _MAX_CTRL_BYTES:
            raise ValueError(f"Zygote fork request length out of range: {length}")
        body = _recv_exact(sock, length)
        return json.loads(body.decode("utf-8")), fd_list
    except Exception:
        _close_fds(*fd_list)
        raise


def _reap_children(children: dict[int, int]) -> None:
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return
        status_w = children.pop(pid, None)
        if status_w is not None:
            rc = os.waitstatus_to_exitcode(status)
            with contextlib.suppress(OSError):
                os.write(status_w, struct.pack("!i", rc))
            _close_fds(status_w)


def _add_pythonpath_entries(py_path: str, cwd: str | None) -> None:
    insert_at = 1 if (isinstance(cwd, str) and cwd and sys.path and sys.path[0] == cwd) else 0
    for entry in reversed(py_path.split(os.pathsep)):
        if entry and entry not in sys.path:
            sys.path.insert(insert_at, entry)


def _run_forked_child(
    *,
    req: dict[str, Any],
    stdin_r: int,
    stdout_w: int,
    stderr_w: int,
    close_fds: list[int],
    worker_main: Any,
    base_cwd: str | None = None,
) -> None:
    try:
        signal.set_wakeup_fd(-1)
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        os.setsid()
        _close_fds(*close_fds)
        os.dup2(stdin_r, 0)
        os.dup2(stdout_w, 1)
        os.dup2(stderr_w, 2)
        for fd in (stdin_r, stdout_w, stderr_w):
            if fd > 2:
                _close_fds(fd)
        sys.stdin = os.fdopen(0, encoding="utf-8", closefd=False)
        sys.stdout = os.fdopen(1, "w", encoding="utf-8", buffering=1, closefd=False)
        sys.stderr = os.fdopen(2, "w", encoding="utf-8", buffering=1, closefd=False)
        cwd = req.get("cwd")
        if isinstance(cwd, str) and cwd:
            if base_cwd is None or cwd != base_cwd:
                os.chdir(cwd)
            if sys.path:
                if sys.path[0] != cwd:
                    sys.path[0] = cwd
            else:
                sys.path.insert(0, cwd)
        env_set = req.get("env_set")
        env_del = req.get("env_del")
        env = req.get("env")
        if isinstance(env, dict):
            os.environ.clear()
            os.environ.update({str(k): str(v) for k, v in env.items()})
            py_path = env.get("PYTHONPATH")
            if isinstance(py_path, str) and py_path:
                _add_pythonpath_entries(py_path, cwd if isinstance(cwd, str) else None)
            importlib.invalidate_caches()
        else:
            py_path_changed = False
            if isinstance(env_del, list) and env_del:
                for key in env_del:
                    skey = str(key)
                    os.environ.pop(skey, None)
                    if skey == "PYTHONPATH":
                        py_path_changed = True
            if isinstance(env_set, dict) and env_set:
                for k, v in env_set.items():
                    os.environ[str(k)] = str(v)
                py_path = env_set.get("PYTHONPATH")
                if isinstance(py_path, str) and py_path:
                    _add_pythonpath_entries(py_path, cwd if isinstance(cwd, str) else None)
                    py_path_changed = True
            if py_path_changed:
                importlib.invalidate_caches()
        asyncio.run(worker_main())
        with contextlib.suppress(Exception):
            sys.stdout.flush()
            sys.stderr.flush()
        os._exit(0)
    except BaseException:
        with contextlib.suppress(Exception):
            import traceback

            traceback.print_exc(file=sys.stderr)
            sys.stderr.flush()
        os._exit(1)


def _serve_zygote(ctrl_fd: int) -> None:
    """Pre-import worker modules, then fork isolated cell processes on demand."""
    from quartz.kernel.helpers import load_helpers
    from quartz.kernel.worker import _main_oneshot

    # Pre-warm built-in helper imports/caches in copy-on-write memory before fork.
    with contextlib.suppress(Exception):
        load_helpers(cwd=Path("/"), include_builtin_metadata=False)

    ctrl_sock = socket.fromfd(ctrl_fd, socket.AF_UNIX, socket.SOCK_STREAM)
    _close_fds(ctrl_fd)
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    signal.signal(signal.SIGCHLD, lambda _s, _f: None)
    signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)

    base_cwd = os.getcwd()
    children: dict[int, int] = {}
    sel = selectors.DefaultSelector()
    sel.register(ctrl_sock, selectors.EVENT_READ, "ctrl")
    sel.register(wake_r, selectors.EVENT_READ, "wake")
    ctrl_sock.sendall(b"READY\n")

    try:
        while True:
            try:
                events = sel.select()
            except InterruptedError:
                continue
            for key, _ in events:
                if key.data == "wake":
                    with contextlib.suppress(BlockingIOError, OSError):
                        os.read(wake_r, 4096)
                    _reap_children(children)
                    continue
                parsed = _recv_fork_request(ctrl_sock)
                if parsed is None:
                    return
                req, fds = parsed
                if len(fds) != _FD_COUNT:
                    _close_fds(*fds)
                    ctrl_sock.sendall(b'{"error":"expected 4 fds"}\n')
                    continue
                stdin_r, stdout_w, stderr_w, status_w = fds
                pid = os.fork()
                if pid == 0:
                    to_close = [ctrl_sock.fileno(), wake_r, wake_w, status_w, *children.values()]
                    sel_fd = getattr(sel, "fileno", None)
                    if callable(sel_fd):
                        with contextlib.suppress(Exception):
                            to_close.append(int(sel_fd()))
                    _run_forked_child(
                        req=req,
                        stdin_r=stdin_r,
                        stdout_w=stdout_w,
                        stderr_w=stderr_w,
                        close_fds=to_close,
                        worker_main=_main_oneshot,
                        base_cwd=base_cwd,
                    )
                _close_fds(stdin_r, stdout_w, stderr_w)
                children[pid] = status_w
                ctrl_sock.sendall(f'{{"pid":{pid}}}\n'.encode())
    finally:
        sel.close()
        ctrl_sock.close()
        _close_fds(wake_r, wake_w, *children.values())


if __name__ == "__main__":
    _serve_zygote(int(sys.argv[1]))
