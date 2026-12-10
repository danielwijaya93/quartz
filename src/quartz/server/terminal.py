"""Persistent PTY manager running real `quartz` CLI sessions for Mode B (`/terminal`)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import fcntl
import logging
import os
import pty
import re
import signal
import struct
import sys
import termios
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from quartz.server.events import EventBroker, format_sse

logger = logging.getLogger(__name__)

_OSC7501_RE = re.compile(rb"\x1b\]7501;([^\x07\x1b]+)(?:\x07|\x1b\\)")
_FULL_CLEAR_MARKER = b"\x1b[3J\x1b[2J\x1b[H"
_RING_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB replay buffer for mobile reconnects


def _parse_osc7501_payload(raw: bytes) -> dict[str, str]:
    text = raw.decode("utf-8", errors="replace")
    fields: dict[str, str] = {}
    for part in text.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            fields[k.strip()] = v.strip()
    return fields


def _set_pty_winsize(fd: int, rows: int, cols: int) -> None:
    rows = max(5, min(300, rows))
    cols = max(20, min(400, cols))
    packed = struct.pack("HHHH", rows, cols, 0, 0)
    with contextlib.suppress(OSError):
        fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)


@dataclasses.dataclass
class LiveTerminal:
    """A running `quartz` CLI process attached to a server-managed PTY."""

    term_id: str
    cwd: Path
    pid: int
    master_fd: int
    cols: int = 80
    rows: int = 24
    session_id: str | None = None
    title: str | None = None
    created_at: float = dataclasses.field(default_factory=time.time)
    last_activity: float = dataclasses.field(default_factory=time.time)
    alive: bool = True
    exit_code: int | None = None
    seq: int = 0
    ring: deque[tuple[int, bytes]] = dataclasses.field(default_factory=deque)
    ring_bytes: int = 0
    subscribers: set[asyncio.Queue[tuple[str, dict[str, Any], str | None]]] = dataclasses.field(default_factory=set)

    def append_output(self, chunk: bytes) -> int:
        self.last_activity = time.time()
        self.seq += 1
        self.ring.append((self.seq, chunk))
        self.ring_bytes += len(chunk)
        while self.ring_bytes > _RING_MAX_BYTES and self.ring:
            _, dropped = self.ring.popleft()
            self.ring_bytes -= len(dropped)
        return self.seq

    def replay_bytes(self, after_seq: int | None = None) -> tuple[bytes, str]:
        if after_seq is not None and after_seq >= 0:
            if after_seq >= self.seq:
                return b"", "delta"
            oldest_seq = self.ring[0][0] if self.ring else self.seq + 1
            if after_seq >= oldest_seq - 1:
                delta = b"".join(chunk for s, chunk in self.ring if s > after_seq)
                return delta, "delta"

        # Full replay (cold load, terminal switch, or gap older than ring).
        # Use the full 2 MiB ring, slicing cleanly from the last full-screen
        # rebuild marker (\x1b[3J\x1b[2J\x1b[H) when present so stale pre-clear
        # bytes are never replayed.
        full = b"".join(chunk for _, chunk in self.ring)
        last_clear = full.rfind(_FULL_CLEAR_MARKER)
        if last_clear > 0:
            full = full[last_clear:]
        return full, "full"

    def broadcast(self, event: str, data: dict[str, Any], *, event_id: str | None = None) -> None:
        for q in list(self.subscribers):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait((event, data, event_id))


class TerminalManager:
    """Spawns and manages persistent PTY `quartz` CLI processes."""

    def __init__(
        self,
        default_cwd: Path,
        broker: EventBroker,
        *,
        command: list[str] | None = None,
    ) -> None:
        self.default_cwd = default_cwd.resolve()
        self.broker = broker
        self._command = command or [sys.executable, "-m", "quartz"]
        self._terminals: dict[str, LiveTerminal] = {}
        self._closing_tasks: set[asyncio.Task[None]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def list_terminals(self) -> list[dict[str, Any]]:
        return [
            {
                "term_id": t.term_id,
                "cwd": str(t.cwd),
                "session_id": t.session_id,
                "title": t.title,
                "cols": t.cols,
                "rows": t.rows,
                "alive": t.alive,
                "exit_code": t.exit_code,
                "created_at": t.created_at,
                "last_activity": t.last_activity,
            }
            for t in sorted(self._terminals.values(), key=lambda x: x.created_at)
        ]

    def get(self, term_id: str) -> LiveTerminal | None:
        return self._terminals.get(term_id)

    def create(
        self,
        *,
        cwd: str | None = None,
        cols: int = 80,
        rows: int = 24,
        extra_args: list[str] | None = None,
    ) -> LiveTerminal:
        target_cwd = Path(cwd).expanduser().resolve() if cwd else self.default_cwd
        if not target_cwd.is_dir():
            raise FileNotFoundError(f"Working directory does not exist: {target_cwd}")

        master_fd, slave_fd = pty.openpty()
        _set_pty_winsize(slave_fd, rows, cols)

        env = os.environ.copy()
        env.setdefault("TERM", "xterm-256color")
        env.setdefault("COLORTERM", "truecolor")
        env["QUARTZ_OSC7501"] = "1"
        env["QUARTZ_MOUSE"] = "0"

        argv = [*self._command, *(extra_args or [])]
        pid = os.fork()
        if pid == 0:
            try:
                os.close(master_fd)
                os.setsid()
                with contextlib.suppress(OSError):
                    fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
                os.dup2(slave_fd, 0)
                os.dup2(slave_fd, 1)
                os.dup2(slave_fd, 2)
                if slave_fd > 2:
                    os.close(slave_fd)
                os.chdir(str(target_cwd))
                os.execvpe(argv[0], argv, env)
            except BaseException:
                os._exit(127)

        os.close(slave_fd)
        flags = fcntl.fcntl(master_fd, fcntl.F_GETFL)
        fcntl.fcntl(master_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

        term_id = f"term-{uuid.uuid4().hex[:8]}"
        term = LiveTerminal(
            term_id=term_id,
            cwd=target_cwd,
            pid=pid,
            master_fd=master_fd,
            cols=cols,
            rows=rows,
        )
        self._terminals[term_id] = term
        loop = asyncio.get_running_loop()
        self._loop = loop
        loop.add_reader(master_fd, self._on_pty_readable, term)
        return term

    def _on_pty_readable(self, term: LiveTerminal) -> None:
        try:
            chunk = os.read(term.master_fd, 16384)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""

        if not chunk:
            self._handle_pty_eof(term)
            return

        self._inspect_osc7501(term, chunk)
        seq = term.append_output(chunk)
        term.broadcast("output", {"b64": base64.b64encode(chunk).decode("ascii"), "seq": seq}, event_id=str(seq))

    def _inspect_osc7501(self, term: LiveTerminal, chunk: bytes) -> None:
        if b"\x1b]7501;" not in chunk:
            return
        for match in _OSC7501_RE.finditer(chunk):
            fields = _parse_osc7501_payload(match.group(1))
            state = fields.get("state", "")
            if state == "session":
                if "session_id" in fields:
                    term.session_id = fields["session_id"] or None
                if "title_b64" in fields:
                    raw_b64 = fields["title_b64"]
                    if not raw_b64:
                        term.title = None
                    else:
                        with contextlib.suppress(Exception):
                            decoded = base64.b64decode(raw_b64.encode("ascii")).decode("utf-8", errors="replace").strip()
                            term.title = decoded or None
                elif "title" in fields:
                    term.title = fields["title"] or None
            elif state in {"done", "error", "blocked"}:
                title = fields.get("title") or term.title or f"Quartz terminal ({term.cwd.name})"
                body = fields.get("msg") or f"Terminal state: {state}"
                ev_name = "turn_error" if state == "error" else "turn_done"
                self.broker.publish_notification(
                    ev_name,
                    {
                        "term_id": term.term_id,
                        "title": title,
                        "body": body,
                        "cwd": str(term.cwd),
                        "mode": "terminal",
                    },
                )

    def _handle_pty_eof(self, term: LiveTerminal) -> None:
        if self._loop is not None:
            with contextlib.suppress(Exception):
                self._loop.remove_reader(term.master_fd)
        with contextlib.suppress(OSError):
            os.close(term.master_fd)
        exit_code: int | None = None
        with contextlib.suppress(ChildProcessError, OSError):
            _, status = os.waitpid(term.pid, os.WNOHANG)
            if status:
                exit_code = os.waitstatus_to_exitcode(status)
        term.alive = False
        term.exit_code = exit_code
        term.broadcast("exit", {"exit_code": exit_code})

    def write_input(self, term_id: str, data: str) -> None:
        term = self._terminals.get(term_id)
        if term is None:
            raise FileNotFoundError(f"Terminal not found: {term_id}")
        if not term.alive:
            raise ValueError("Terminal process has exited")
        raw = data.encode("utf-8")
        os.write(term.master_fd, raw)
        term.last_activity = time.time()

    def resize(self, term_id: str, cols: int, rows: int) -> None:
        term = self._terminals.get(term_id)
        if term is None:
            raise FileNotFoundError(f"Terminal not found: {term_id}")
        term.cols = cols
        term.rows = rows
        if term.alive:
            _set_pty_winsize(term.master_fd, rows, cols)

    def _terminate_now(self, term: LiveTerminal) -> None:
        if self._loop is not None:
            with contextlib.suppress(Exception):
                self._loop.remove_reader(term.master_fd)
        if term.alive:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(term.pid, signal.SIGTERM)
            with contextlib.suppress(OSError):
                os.close(term.master_fd)
            term.alive = False

    @staticmethod
    def _poll_process_exit(pid: int) -> tuple[bool, int | None]:
        try:
            waited_pid, status = os.waitpid(pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            return True, None
        if waited_pid == 0:
            return False, None
        return True, (os.waitstatus_to_exitcode(status) if status else 0)

    async def _graceful_shutdown(self, term: LiveTerminal, grace_s: float) -> None:
        deadline = time.monotonic() + max(0.2, grace_s)
        try:
            while term.alive and time.monotonic() < deadline:
                exited, code = self._poll_process_exit(term.pid)
                if exited:
                    if code is not None:
                        term.exit_code = code
                    self._handle_pty_eof(term)
                    return
                await asyncio.sleep(0.15)
        finally:
            if term.alive:
                self._terminate_now(term)

    def kill(self, term_id: str, *, force: bool = False, grace_s: float = 6.0) -> bool:
        term = self._terminals.pop(term_id, None)
        if term is None:
            return False
        term.broadcast("exit", {"exit_code": term.exit_code})
        if not term.alive:
            return True
        if force or self._loop is None or self._loop.is_closed():
            self._terminate_now(term)
            return True

        # Ask Quartz to exit cleanly via /exit so normal exit hooks (auto-rename) run.
        with contextlib.suppress(OSError):
            os.write(term.master_fd, b"\x1b\x15/exit\r")
        task = self._loop.create_task(self._graceful_shutdown(term, grace_s))
        self._closing_tasks.add(task)
        task.add_done_callback(self._closing_tasks.discard)
        return True

    async def subscribe(
        self,
        term_id: str,
        *,
        after_seq: int | None = None,
        ping_interval_s: float = 20.0,
    ) -> AsyncIterator[str]:
        term = self._terminals.get(term_id)
        if term is None:
            yield format_sse("error", {"error": "Terminal not found"})
            return

        q: asyncio.Queue[tuple[str, dict[str, Any], str | None]] = asyncio.Queue(maxsize=512)
        term.subscribers.add(q)
        try:
            replay, replay_mode = term.replay_bytes(after_seq=after_seq)
            yield format_sse(
                "connected",
                {
                    "term_id": term.term_id,
                    "cwd": str(term.cwd),
                    "session_id": term.session_id,
                    "title": term.title,
                    "alive": term.alive,
                    "seq": term.seq,
                    "replay_mode": replay_mode,
                    "replay_b64": base64.b64encode(replay).decode("ascii") if replay else "",
                },
                event_id=str(term.seq),
            )
            while True:
                try:
                    event, data, event_id = await asyncio.wait_for(q.get(), timeout=ping_interval_s)
                    yield format_sse(event, data, event_id=event_id)
                    if event == "exit":
                        break
                except TimeoutError:
                    yield ": ping\n\n"
        finally:
            term.subscribers.discard(q)

    def _kill_all_now(self) -> None:
        for term_id in list(self._terminals.keys()):
            self.kill(term_id, force=True)

    def initiate_shutdown(self) -> None:
        """Close active PTYs and wake SSE streams safely from a signal handler."""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._kill_all_now)
                return
        self._kill_all_now()

    async def close_all(self) -> None:
        self._kill_all_now()
        for task in list(self._closing_tasks):
            task.cancel()
        if self._closing_tasks:
            await asyncio.gather(*list(self._closing_tasks), return_exceptions=True)
