"""Persistent PTY manager running real `quartz` CLI sessions for Mode B (`/terminal`)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import fcntl
import itertools
import logging
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path

from quartz.media import IMAGE_MIME_TYPES
from quartz.server.events import EventBroker, format_sse
from quartz.server.files import (
    download_url_for_rel_path,
    guess_server_mime_type,
    preview_url_for_rel_path,
    resolve_workspace_path,
)
from quartz.server.types import (
    ArtifactPayload,
    NotificationPayload,
    ReplayMode,
    TerminalConnectedPayload,
    TerminalExitPayload,
    TerminalOutputPayload,
    TerminalSSEPayload,
    TerminalStatus,
    TerminalStatusPayload,
    TerminalSummaryPayload,
)

logger = logging.getLogger(__name__)

_OSC7501_PREFIX = b"\x1b]7501;"
_OSC7501_RE = re.compile(rb"\x1b\]7501;([^\x07\x1b]+)(?:\x07|\x1b\\)")
_FULL_CLEAR_MARKER = b"\x1b[3J\x1b[2J\x1b[H"
_RING_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB replay buffer for mobile reconnects
_DEAD_TERM_TTL_S = 300.0
_MAX_ARTIFACTS = 50
MAX_INPUT_BYTES = 1 * 1024 * 1024  # 1 MiB cap per /input request


def _trailing_osc_carry(buf: bytes) -> bytes:
    """Return a trailing partial OSC 7501 introducer prefix if present."""
    tail = buf[-8:]
    for prefix_len in range(min(len(tail), len(_OSC7501_PREFIX) - 1), 0, -1):
        if _OSC7501_PREFIX.startswith(tail[-prefix_len:]):
            return tail[-prefix_len:]
    return b""


def _clamp_winsize(rows: int, cols: int) -> tuple[int, int]:
    return max(5, min(300, rows)), max(20, min(400, cols))


def _decode_b64_text(raw: str) -> str:
    try:
        return base64.b64decode(raw.encode("ascii"), validate=True).decode("utf-8", errors="replace").strip()
    except Exception:
        return raw.strip()


def _parse_osc7501_payload(raw: bytes) -> dict[str, str]:
    text = raw.decode("utf-8", errors="replace")
    colon_format = ";" not in text and ":" in text
    sep = ":" if colon_format else ";"
    fields: dict[str, str] = {}
    for part in text.split(sep):
        if "=" in part:
            k, v = part.split("=", 1)
            fields[k.strip()] = v.strip()
    if colon_format:
        for key in ("title", "msg"):
            if fields.get(key):
                fields[key] = _decode_b64_text(fields[key])
    return fields


def _set_pty_winsize(fd: int, rows: int, cols: int) -> None:
    rows, cols = _clamp_winsize(rows, cols)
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
    status: TerminalStatus = "idle"
    status_message: str | None = None
    status_updated_at: float = dataclasses.field(default_factory=time.time)
    in_inbox: bool = False
    created_at: float = dataclasses.field(default_factory=time.time)
    last_activity: float = dataclasses.field(default_factory=time.time)
    alive: bool = True
    closing: bool = False
    exited_at: float | None = None
    exit_code: int | None = None
    seq: int = 0
    ring: deque[tuple[int, bytes]] = dataclasses.field(default_factory=deque)
    ring_bytes: int = 0
    _osc_carry: bytes = b""
    artifacts: list[ArtifactPayload] = dataclasses.field(default_factory=list)
    subscribers: set[asyncio.Queue[str | None]] = dataclasses.field(default_factory=set)
    proc: subprocess.Popen[bytes] | None = dataclasses.field(default=None, repr=False)

    def record_artifact(self, artifact: ArtifactPayload) -> None:
        self.artifacts = [a for a in self.artifacts if a["rel_path"] != artifact["rel_path"]]
        self.artifacts.insert(0, artifact)
        if len(self.artifacts) > _MAX_ARTIFACTS:
            del self.artifacts[_MAX_ARTIFACTS:]

    def status_dict(self) -> TerminalStatusPayload:
        return {
            "term_id": self.term_id,
            "cwd": str(self.cwd),
            "session_id": self.session_id,
            "title": self.title,
            "status": self.status,
            "status_message": self.status_message,
            "status_updated_at": self.status_updated_at,
            "in_inbox": self.in_inbox,
            "alive": self.alive and not self.closing,
            "exit_code": self.exit_code,
        }

    def append_output(self, chunk: bytes) -> int:
        self.last_activity = time.time()
        self.seq += 1
        self.ring.append((self.seq, chunk))
        self.ring_bytes += len(chunk)
        while self.ring_bytes > _RING_MAX_BYTES and self.ring:
            _, dropped = self.ring.popleft()
            self.ring_bytes -= len(dropped)
        return self.seq

    def replay_bytes(self, after_seq: int | None = None) -> tuple[bytes, ReplayMode]:
        if after_seq is not None and after_seq >= 0:
            if after_seq >= self.seq:
                return b"", "delta"
            oldest_seq = self.ring[0][0] if self.ring else self.seq + 1
            if after_seq >= oldest_seq - 1:
                start_idx = after_seq - oldest_seq + 1
                delta = b"".join(chunk for _, chunk in itertools.islice(self.ring, start_idx, None))
                return delta, "delta"

        # Full replay (cold load, terminal switch, or gap older than ring).
        # Use the full 2 MiB ring, slicing cleanly from the last full-screen
        # rebuild marker (\x1b[3J\x1b[2J\x1b[H) when present so stale pre-clear
        # bytes are never replayed.
        full = b"".join(chunk for _, chunk in self.ring)
        last_clear = full.rfind(_FULL_CLEAR_MARKER)
        if last_clear > 0:
            full = full[last_clear:]
        # Skip any orphaned leading UTF-8 continuation bytes after ring eviction.
        idx = 0
        limit = min(len(full), 3)
        while idx < limit and 0x80 <= full[idx] < 0xC0:
            idx += 1
        if idx:
            full = full[idx:]
        return full, "full"

    def broadcast(self, event: str, data: TerminalSSEPayload, *, event_id: str | None = None) -> None:
        if not self.subscribers:
            return
        frame = format_sse(event, data, event_id=event_id)
        for q in list(self.subscribers):
            if q.full():
                # Evict slow subscriber so it reconnects for a clean full replay
                # rather than dropping chunks mid-ANSI/UTF-8 sequence.
                self.subscribers.discard(q)
                while not q.empty():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(None)
                continue
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(frame)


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
        self._graceful_tasks: set[asyncio.Task[None]] = set()
        self._reap_tasks: set[asyncio.Task[None]] = set()
        self._reaping_terms: dict[str, LiveTerminal] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def _evict_stale_rings(self) -> None:
        now = time.time()
        for t in self._terminals.values():
            if not t.alive and t.ring_bytes > 0 and t.exited_at is not None and (now - t.exited_at) > _DEAD_TERM_TTL_S:
                t.ring.clear()
                t.ring_bytes = 0

    def list_terminals(self) -> list[TerminalSummaryPayload]:
        self._evict_stale_rings()
        return [
            TerminalSummaryPayload(
                term_id=t.term_id,
                cwd=str(t.cwd),
                session_id=t.session_id,
                title=t.title,
                status=t.status,
                status_message=t.status_message,
                status_updated_at=t.status_updated_at,
                in_inbox=t.in_inbox,
                alive=t.alive,
                exit_code=t.exit_code,
                cols=t.cols,
                rows=t.rows,
                created_at=t.created_at,
                last_activity=t.last_activity,
            )
            for t in sorted(self._terminals.values(), key=lambda x: x.created_at)
        ]

    def dismiss(self, term_id: str) -> bool:
        """Clear a terminal from Inbox without closing or exiting the session."""
        term = self._terminals.get(term_id)
        if term is None:
            return False
        if term.in_inbox:
            term.in_inbox = False
            self._publish_terminal_status(term)
        return True

    def _publish_terminal_status(self, term: LiveTerminal) -> None:
        self.broker.publish_notification("terminal_status", term.status_dict())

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
        loop = asyncio.get_running_loop()
        term = self._spawn_terminal(cwd=cwd, cols=cols, rows=rows, extra_args=extra_args)
        self._loop = loop
        loop.add_reader(term.master_fd, self._on_pty_readable, term)
        self._terminals[term.term_id] = term
        return term

    async def async_create(
        self,
        *,
        cwd: str | None = None,
        cols: int = 80,
        rows: int = 24,
        extra_args: list[str] | None = None,
    ) -> LiveTerminal:
        loop = asyncio.get_running_loop()
        term = await asyncio.to_thread(self._spawn_terminal, cwd=cwd, cols=cols, rows=rows, extra_args=extra_args)
        self._loop = loop
        loop.add_reader(term.master_fd, self._on_pty_readable, term)
        self._terminals[term.term_id] = term
        return term

    def _spawn_terminal(
        self,
        *,
        cwd: str | None = None,
        cols: int = 80,
        rows: int = 24,
        extra_args: list[str] | None = None,
    ) -> LiveTerminal:
        self._evict_stale_rings()
        target_cwd = Path(cwd).expanduser().resolve() if cwd else self.default_cwd
        if not target_cwd.is_dir():
            raise FileNotFoundError(f"Working directory does not exist: {target_cwd}")

        rows, cols = _clamp_winsize(rows, cols)
        term_id = f"term-{uuid.uuid4().hex[:8]}"
        master_fd, slave_fd = pty.openpty()
        slave_open = True
        proc: subprocess.Popen[bytes] | None = None
        try:
            _set_pty_winsize(slave_fd, rows, cols)

            env = os.environ.copy()
            env.setdefault("TERM", "xterm-256color")
            env.setdefault("COLORTERM", "truecolor")
            env["QUARTZ_OSC7501"] = "1"
            env["QUARTZ_TERM_ID"] = term_id
            env["QUARTZ_MOUSE"] = "0"

            argv = [*self._command, *(extra_args or [])]
            # subprocess owns the fork/exec (its C path only runs async-signal-safe
            # work in the child); the _pty_spawn shim does setsid/ioctl/exec.
            # No os.fork() of this multi-threaded server process.
            proc = subprocess.Popen(
                [sys.executable, "-m", "quartz.server._pty_spawn", "--cwd", str(target_cwd), "--", *argv],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=env,
                close_fds=True,
            )
            pid = proc.pid

            os.close(slave_fd)
            slave_open = False
            flags = fcntl.fcntl(master_fd, fcntl.F_GETFL)
            fcntl.fcntl(master_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

            return LiveTerminal(
                term_id=term_id,
                cwd=target_cwd,
                pid=pid,
                master_fd=master_fd,
                cols=cols,
                rows=rows,
                proc=proc,
            )
        except BaseException:
            if slave_open:
                with contextlib.suppress(OSError):
                    os.close(slave_fd)
            with contextlib.suppress(OSError):
                os.close(master_fd)
            if proc is not None and proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(OSError):
                    proc.wait(timeout=1.0)
            raise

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
        output_payload: TerminalOutputPayload = {"b64": base64.b64encode(chunk).decode("ascii"), "seq": seq}
        term.broadcast("output", output_payload, event_id=str(seq))

    def _inspect_osc7501(self, term: LiveTerminal, chunk: bytes) -> None:
        if term.closing or term.term_id not in self._terminals:
            return
        buf = term._osc_carry + chunk
        term._osc_carry = b""
        if _OSC7501_PREFIX not in buf:
            term._osc_carry = _trailing_osc_carry(buf)
            return

        last_end = 0
        for match in _OSC7501_RE.finditer(buf):
            last_end = match.end()
            fields = _parse_osc7501_payload(match.group(1))
            state = fields.get("state", "")
            if state == "session":
                prev_sid, prev_title = term.session_id, term.title
                if "session_id" in fields:
                    term.session_id = fields["session_id"] or None
                if "title_b64" in fields:
                    raw_b64 = fields["title_b64"]
                    if not raw_b64:
                        term.title = None
                    else:
                        with contextlib.suppress(Exception):
                            decoded = (
                                base64.b64decode(raw_b64.encode("ascii")).decode("utf-8", errors="replace").strip()
                            )
                            term.title = decoded or None
                elif "title" in fields:
                    term.title = fields["title"] or None
                if (term.session_id, term.title) != (prev_sid, prev_title):
                    self._publish_terminal_status(term)
            elif state == "working":
                term.status = "working"
                term.status_message = fields.get("msg") or None
                term.status_updated_at = time.time()
                term.in_inbox = False
                self._publish_terminal_status(term)
            elif state in {"idle", "clear"}:
                term.status = "idle"
                term.status_message = None
                term.status_updated_at = time.time()
                if state == "clear":
                    term.in_inbox = False
                self._publish_terminal_status(term)
            elif state == "artifact":
                artifact = self._build_artifact_payload(term, fields)
                if artifact is not None:
                    term.record_artifact(artifact)
                    term.broadcast("artifact", artifact)
            elif state == "done" or state == "error":
                term.status = state
                term.status_message = fields.get("msg") or None
                term.status_updated_at = time.time()
                term.in_inbox = True
                self._publish_terminal_status(term)
                raw_title = fields.get("title") or ""
                title = (
                    raw_title
                    if raw_title and raw_title.lower() != "quartz"
                    else (term.title or f"Quartz terminal ({term.cwd.name})")
                )
                body = term.status_message or f"Terminal state: {state}"
                ev_name = "turn_error" if state == "error" else "turn_done"
                notif_payload: NotificationPayload = {
                    "term_id": term.term_id,
                    "title": title,
                    "body": body,
                    "cwd": str(term.cwd),
                    "mode": "terminal",
                }
                self.broker.publish_notification(ev_name, notif_payload)

        # Keep an unterminated OSC 7501 sequence or partial introducer at the tail.
        rem = buf[last_end:]
        osc_start = rem.rfind(_OSC7501_PREFIX)
        if osc_start >= 0 and len(rem) - osc_start <= 4096:
            term._osc_carry = rem[osc_start:]
        else:
            term._osc_carry = _trailing_osc_carry(rem)

    @staticmethod
    def _build_artifact_payload(term: LiveTerminal, fields: dict[str, str]) -> ArtifactPayload | None:
        raw_path_b64 = fields.get("path_b64", "")
        raw_path = _decode_b64_text(raw_path_b64) if raw_path_b64 else fields.get("path", "")
        if not raw_path:
            return None
        try:
            resolved = resolve_workspace_path(term.cwd, raw_path)
            rel_path = resolved.relative_to(term.cwd.resolve()).as_posix()
        except ValueError:
            return None
        suffix = resolved.suffix.lower()
        raw_name_b64 = fields.get("name_b64", "")
        name = (_decode_b64_text(raw_name_b64) if raw_name_b64 else fields.get("name", "")) or resolved.name
        mime_type = (fields.get("mime") or "").strip() or guess_server_mime_type(resolved.name, suffix)
        size = 0
        raw_size = (fields.get("size") or "").strip()
        if raw_size:
            with contextlib.suppress(ValueError):
                size = max(0, int(raw_size))
        elif resolved.is_file():
            with contextlib.suppress(OSError):
                size = resolved.stat().st_size
        return {
            "name": name,
            "rel_path": rel_path,
            "size": size,
            "mime_type": mime_type,
            "is_image": suffix in IMAGE_MIME_TYPES,
            "is_html": suffix in {".html", ".htm"},
            "is_svg": suffix == ".svg",
            "created_at": time.time(),
            "download_url": download_url_for_rel_path(term.term_id, rel_path),
            "preview_url": preview_url_for_rel_path(term.term_id, rel_path, suffix),
        }

    def _close_master_fd(self, term: LiveTerminal) -> None:
        fd = term.master_fd
        if fd < 0:
            return
        term.master_fd = -1
        if self._loop is not None:
            with contextlib.suppress(Exception):
                self._loop.remove_reader(fd)
        with contextlib.suppress(OSError):
            os.close(fd)

    @staticmethod
    def _signal_term(term: LiveTerminal, sig: int) -> None:
        if term.pid <= 1:
            return
        try:
            os.killpg(term.pid, sig)
        except ProcessLookupError:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.kill(term.pid, sig)
        except OSError:
            pass

    @staticmethod
    def _poll_term_exit(term: LiveTerminal) -> tuple[bool, int | None]:
        if term.proc is not None:
            rc = term.proc.poll()
            if rc is None:
                return False, None
            return True, rc
        if term.pid <= 1:
            return True, term.exit_code
        try:
            waited_pid, status = os.waitpid(term.pid, os.WNOHANG)
        except ChildProcessError, OSError:
            return True, term.exit_code
        if waited_pid == 0:
            return False, None
        return True, os.waitstatus_to_exitcode(status)

    def _schedule_reap(self, term: LiveTerminal, *, escalate_sigkill: bool = False) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            if escalate_sigkill:
                self._signal_term(term, signal.SIGKILL)
            self._poll_term_exit(term)
            return

        self._reaping_terms[term.term_id] = term

        async def _reap() -> None:
            try:
                deadline = time.monotonic() + (2.0 if escalate_sigkill else 5.0)
                while time.monotonic() < deadline:
                    exited, code = self._poll_term_exit(term)
                    if exited:
                        if code is not None and term.exit_code is None:
                            term.exit_code = code
                        return
                    await asyncio.sleep(0.05)
                if escalate_sigkill:
                    self._signal_term(term, signal.SIGKILL)
                    for _ in range(20):
                        exited, code = self._poll_term_exit(term)
                        if exited:
                            if code is not None and term.exit_code is None:
                                term.exit_code = code
                            return
                        await asyncio.sleep(0.05)
            finally:
                self._reaping_terms.pop(term.term_id, None)

        task = loop.create_task(_reap())
        self._reap_tasks.add(task)
        task.add_done_callback(self._reap_tasks.discard)

    def _handle_pty_eof(self, term: LiveTerminal) -> None:
        self._close_master_fd(term)
        exited, code = self._poll_term_exit(term)
        if exited and code is not None:
            term.exit_code = code
        elif not exited:
            self._schedule_reap(term, escalate_sigkill=False)
        term.alive = False
        term.exited_at = time.time()
        term.in_inbox = False
        self._publish_terminal_status(term)
        exit_payload: TerminalExitPayload = {"exit_code": term.exit_code}
        term.broadcast("exit", exit_payload)

    def write_input(self, term_id: str, data: str) -> None:
        term = self._terminals.get(term_id)
        if term is None:
            raise FileNotFoundError(f"Terminal not found: {term_id}")
        if not term.alive or term.master_fd < 0:
            raise ValueError("Terminal process has exited")
        raw = data.encode("utf-8")
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError(f"Input exceeds {MAX_INPUT_BYTES // (1024 * 1024)} MiB limit")
        view = memoryview(raw)
        written = 0
        while written < len(view):
            try:
                n = os.write(term.master_fd, view[written:])
            except BlockingIOError:
                _, ready, _ = select.select([], [term.master_fd], [], 0.5)
                if not ready:
                    raise TimeoutError("Timed out writing to terminal PTY") from None
                continue
            if n <= 0:
                raise OSError("Short write to terminal PTY")
            written += n
        term.last_activity = time.time()

    async def async_write_input(self, term_id: str, data: str, *, timeout: float = 5.0) -> None:
        term = self._terminals.get(term_id)
        if term is None:
            raise FileNotFoundError(f"Terminal not found: {term_id}")
        if not term.alive or term.master_fd < 0:
            raise ValueError("Terminal process has exited")
        raw = data.encode("utf-8")
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError(f"Input exceeds {MAX_INPUT_BYTES // (1024 * 1024)} MiB limit")
        view = memoryview(raw)
        written = 0
        loop = asyncio.get_running_loop()
        deadline = time.monotonic() + max(0.1, timeout)
        while written < len(view):
            if not term.alive or term.master_fd < 0:
                raise ValueError("Terminal process has exited")
            try:
                n = os.write(term.master_fd, view[written:])
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out writing to terminal PTY") from None
                fd = term.master_fd
                ready_fut: asyncio.Future[None] = loop.create_future()

                def _on_writable(fut: asyncio.Future[None] = ready_fut) -> None:
                    if not fut.done():
                        fut.set_result(None)

                loop.add_writer(fd, _on_writable)
                try:
                    await asyncio.wait_for(ready_fut, timeout=remaining)
                except TimeoutError:
                    raise TimeoutError("Timed out writing to terminal PTY") from None
                finally:
                    with contextlib.suppress(Exception):
                        loop.remove_writer(fd)
                continue
            if n <= 0:
                raise OSError("Short write to terminal PTY")
            written += n
        term.last_activity = time.time()

    def resize(self, term_id: str, cols: int, rows: int) -> None:
        term = self._terminals.get(term_id)
        if term is None:
            raise FileNotFoundError(f"Terminal not found: {term_id}")
        clamped_rows, clamped_cols = _clamp_winsize(rows, cols)
        term.cols = clamped_cols
        term.rows = clamped_rows
        if term.alive and term.master_fd >= 0:
            _set_pty_winsize(term.master_fd, clamped_rows, clamped_cols)

    def _terminate_now(self, term: LiveTerminal) -> None:
        self._close_master_fd(term)
        if term.alive:
            term.alive = False
            term.exited_at = time.time()
            self._signal_term(term, signal.SIGTERM)
            exited, code = self._poll_term_exit(term)
            if exited:
                if code is not None:
                    term.exit_code = code
            else:
                self._schedule_reap(term, escalate_sigkill=True)

    async def _graceful_shutdown(self, term: LiveTerminal, grace_s: float) -> None:
        deadline = time.monotonic() + max(0.2, grace_s)
        try:
            while term.alive and time.monotonic() < deadline:
                exited, code = self._poll_term_exit(term)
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
        term.closing = True
        term.in_inbox = False
        self._publish_terminal_status(term)
        exit_payload: TerminalExitPayload = {"exit_code": term.exit_code}
        term.broadcast("exit", exit_payload)
        if not term.alive:
            return True
        if force or self._loop is None or self._loop.is_closed():
            self._terminate_now(term)
            return True

        # Ask Quartz to exit cleanly via /exit so normal exit hooks (auto-rename) run.
        with contextlib.suppress(OSError):
            os.write(term.master_fd, b"\x1b\x15/exit\r")
        task = self._loop.create_task(self._graceful_shutdown(term, grace_s))
        self._graceful_tasks.add(task)
        task.add_done_callback(self._graceful_tasks.discard)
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

        q: asyncio.Queue[str | None] = asyncio.Queue(maxsize=512)
        term.subscribers.add(q)
        try:
            replay, replay_mode = term.replay_bytes(after_seq=after_seq)
            connected_payload: TerminalConnectedPayload = {
                "term_id": term.term_id,
                "cwd": str(term.cwd),
                "session_id": term.session_id,
                "title": term.title,
                "status": term.status,
                "status_message": term.status_message,
                "status_updated_at": term.status_updated_at,
                "in_inbox": term.in_inbox,
                "alive": term.alive and not term.closing,
                "seq": term.seq,
                "replay_mode": replay_mode,
                "replay_b64": base64.b64encode(replay).decode("ascii") if replay else "",
            }
            yield format_sse("connected", connected_payload, event_id=str(term.seq))
            if not term.alive or term.closing:
                yield format_sse("exit", {"exit_code": term.exit_code})
                return
            while True:
                try:
                    frame = await asyncio.wait_for(q.get(), timeout=ping_interval_s)
                    if frame is None:
                        break
                    yield frame
                    if "\nevent: exit\n" in f"\n{frame}":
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
        graceful = list(self._graceful_tasks)
        for task in graceful:
            task.cancel()
        if graceful:
            await asyncio.gather(*graceful, return_exceptions=True)

        self._kill_all_now()

        reaps = list(self._reap_tasks)
        if reaps:
            try:
                await asyncio.wait_for(asyncio.gather(*reaps, return_exceptions=True), timeout=3.0)
            except TimeoutError:
                for term in list(self._reaping_terms.values()):
                    self._signal_term(term, signal.SIGKILL)
                    self._poll_term_exit(term)
                for task in reaps:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*reaps, return_exceptions=True)
