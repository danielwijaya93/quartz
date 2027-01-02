"""Report quartz's state to Herdr and OSC 7501 / 7577 terminals.

Two protocols are supported:

1. **Modern ``herdr-core`` (``hc``) / ``herdr-app`` and OSC 7501 terminals**
   (Ghostty, Rex, etc.): emits **OSC 7501** (Program Status Protocol) directly
   to the terminal stream for ``working``/``idle``/``blocked``/``done``/``error``
   and ``clear`` states with ``app=quartz``, plus **OSC 7577** (Program Resume
   Protocol, signed with ``OSC7577_TOKEN``) so ``hc keep`` and server restarts
   reopen the same quartz session. Also sets the Linux process name (``comm``)
   to ``quartz`` via ``prctl(PR_SET_NAME)`` so ``herdr-core``'s foreground
   process detection reports ``quartz`` instead of ``python``.

2. **Legacy Herdr TUI** (``HERDR_ENV=1``, ``HERDR_PANE_ID``, ``HERDR_BIN_PATH``):
   retains the background daemon thread that invokes ``herdr pane report-agent``
   and ``herdr pane release-agent`` (https://herdr.dev/docs/add-herdr-support/).

Outside a supported terminal every entry point is a no-op. Every report is
best-effort and never raises.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TextIO

logger = logging.getLogger(__name__)

SOURCE = "quartz"
AGENT = "quartz"
SESSION_COMMAND = "quartz"

_REPORT_TIMEOUT_S = 1.0
_FLUSH_TIMEOUT_S = 2.0
#: Herdr only reads ``resume_argv`` (the ``--`` command tail) from 0.9.2 on.
_RESUME_MIN_VERSION = (0, 9, 2)

_OSC7501_MAX_TITLE_BYTES = 192
_OSC7501_MAX_MSG_BYTES = 2048
_OSC7501_VALID_KINDS = frozenset({"permission", "question", "auth"})
_OSC7577_TOKEN_ENV = "OSC7577_TOKEN"
_PR_SET_NAME = 15

#: Shared lock serializing writes to the interactive terminal stream so OSC
#: 7501/7577 updates cannot interleave mid-synchronized ANSI frame.
TERMINAL_WRITE_LOCK = threading.RLock()

#: ``argv``, ``timeout`` -> stdout when the command succeeded, else ``None``.
Runner = Callable[[Sequence[str], float], str | None]


def _run(argv: Sequence[str], timeout: float) -> str | None:
    """Run one legacy herdr CLI call; ``None`` on any failure, never raises."""
    try:
        proc = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if proc.returncode != 0:
        logger.debug("herdr %s exited %s: %s", argv[1:3], proc.returncode, proc.stderr.strip())
        return None
    return proc.stdout


@dataclass(frozen=True)
class _Report:
    kind: str  # "state" | "session" | "release"
    state: str | None = None
    message: str | None = None
    session_id: str | None = None


_STOP = _Report(kind="stop")

_VERSION_PATTERN = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def _parse_version(text: str | None) -> tuple[int, int, int] | None:
    if not text:
        return None
    match = _VERSION_PATTERN.search(text)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _sanitize_osc_text(text: str, *, max_bytes: int) -> str:
    """Strip C0/C1 control characters and truncate to ``max_bytes`` UTF-8 bytes."""
    cleaned = "".join(" " if (ord(ch) < 0x20 or ord(ch) == 0x7F or 0x80 <= ord(ch) <= 0x9F) else ch for ch in text)
    collapsed = " ".join(cleaned.split())
    encoded = collapsed.encode("utf-8")
    if len(encoded) <= max_bytes:
        return collapsed
    return encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip()


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def format_osc7501(
    state: str, *, app: str = AGENT, kind: str | None = None, title: str | None = None, message: str | None = None
) -> str:
    """Build an OSC 7501 (Program Status Protocol) escape sequence."""
    parts = [f"state={state}"]
    if state == "blocked" and kind in _OSC7501_VALID_KINDS:
        parts.append(f"kind={kind}")
    if app:
        parts.append(f"app={app}")
    if title and (clean_title := _sanitize_osc_text(title, max_bytes=_OSC7501_MAX_TITLE_BYTES)):
        parts.append(f"title={_b64(clean_title)}")
    if message and (clean_msg := _sanitize_osc_text(message, max_bytes=_OSC7501_MAX_MSG_BYTES)):
        parts.append(f"msg={_b64(clean_msg)}")
    return f"\x1b]7501;{':'.join(parts)}\x1b\\"


def format_osc7577_resume(
    argv: Sequence[str], *, token: str, cwd: str | None = None, pid: int | None = None, timestamp: int | None = None
) -> str:
    """Build a signed OSC 7577 (Program Resume Protocol) escape sequence."""
    parts = [
        f"pid={os.getpid() if pid is None else pid}",
        f"time={int(time.time()) if timestamp is None else timestamp}",
        f"argv={','.join(_b64(arg) for arg in argv)}",
    ]
    if cwd:
        parts.append(f"cwd={_b64(cwd)}")
    body = ":".join(parts)
    mac = hashlib.sha256(f"{body}:{token}".encode()).hexdigest()
    return f"\x1b]7577;{body}:mac={mac}\x1b\\"


def format_osc7577_clear() -> str:
    """Build an OSC 7577 clear sequence for clean process exit."""
    return "\x1b]7577;clear=1\x1b\\"


def set_process_name(name: str = AGENT, *, platform: str | None = None) -> bool:
    """Set the Linux thread/process ``comm`` name so terminals show ``quartz``."""
    active_platform = sys.platform if platform is None else platform
    if not active_platform.startswith("linux"):
        return False
    encoded = name.encode("utf-8")[:15]
    if not encoded:
        return False
    try:
        libc = ctypes.CDLL(None)
        result = libc.prctl(_PR_SET_NAME, ctypes.c_char_p(encoded), 0, 0, 0)
        return result == 0
    except OSError, AttributeError, ValueError:
        return False


def detect(env: Mapping[str, str] | None = None) -> tuple[str, str] | None:
    """Return ``(pane_id, herdr_binary)`` when running inside a legacy Herdr TUI pane."""
    active = os.environ if env is None else env
    if active.get("HERDR_ENV") != "1":
        return None
    pane_id = (active.get("HERDR_PANE_ID") or "").strip()
    if not pane_id:
        return None
    binary = (active.get("HERDR_BIN_PATH") or "").strip() or shutil.which("herdr") or ""
    if not binary:
        return None
    return pane_id, binary


def detect_osc(env: Mapping[str, str] | None = None) -> bool:
    """Return ``True`` when running inside ``herdr-core`` (``hc``), Ghostty, or an OSC 7501 terminal."""
    active = os.environ if env is None else env
    if active.get("QUARTZ_OSC7501") == "1":
        return True
    if active.get("HC_TERMINAL_ID") or active.get("HC_TERMINAL_SOCKET") or active.get(_OSC7577_TOKEN_ENV):
        return True
    return active.get("TERM", "").lower() != "dumb" and active.get("TERM_PROGRAM") == "ghostty"


def _default_terminal_stream() -> TextIO | None:
    """Return the real stdout stream if it is a TTY (bypassing Textual capture)."""
    stream = sys.__stdout__ if sys.__stdout__ is not None else sys.stdout
    try:
        return stream if stream is not None and stream.isatty() else None
    except Exception:
        return None


def _write_osc(seq: str, stream: TextIO | None) -> bool:
    if stream is None:
        return False
    try:
        with TERMINAL_WRITE_LOCK:
            stream.write(seq)
            stream.flush()
        return True
    except Exception:
        return False


class HerdrReporter:
    """Herdr reporter supporting OSC 7501/7577 and legacy ``herdr`` CLI."""

    def __init__(
        self,
        *,
        pane_id: str | None = None,
        binary: str | None = None,
        runner: Runner = _run,
        osc: bool = False,
        stream: TextIO | None = None,
        resume_token: str | None = None,
        cwd: str | None = None,
    ) -> None:
        self._pane_id = pane_id
        self._binary = binary
        self._runner = runner
        self._osc = osc
        self._stream = stream
        self._resume_token = resume_token or None
        self._cwd = cwd
        self._session_id: str | None = None
        self._seq = int(time.time() * 1000) * 1000
        self._lock = threading.Lock()
        self._osc_lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending: _Report | None = None
        self._inflight = False
        self._closed = False
        self._resume_argv: bool | None = None
        self._has_cli = bool(pane_id and binary)
        self._thread: threading.Thread | None = None
        if self._has_cli:
            self._thread = threading.Thread(target=self._loop, name="quartz-herdr", daemon=True)
            self._thread.start()

    # -- reports -------------------------------------------------------

    def _report_state(
        self, state: str, message: str | None = None, *, cli_state: str | None = None, kind: str | None = None
    ) -> None:
        self._emit_osc_state(state, kind=kind, message=message)
        if self._has_cli:
            self._submit(_Report(kind="state", state=cli_state or state, message=message))

    def working(self, message: str | None = None) -> None:
        self._report_state("working", message)

    def idle(self, message: str | None = None) -> None:
        self._report_state("idle", message)

    def done(self, message: str | None = None) -> None:
        self._report_state("done", message, cli_state="idle")

    def error(self, message: str | None = None) -> None:
        self._report_state("error", message, cli_state="idle")

    def blocked(self, message: str | None = None, *, kind: str = "question") -> None:
        self._report_state("blocked", message, kind=kind)

    def set_session(self, session_id: str | None) -> None:
        """Record (and report) the quartz session this pane should reopen."""
        self._session_id = session_id or None
        if self._session_id:
            self._emit_osc_resume(self._session_id)
            if self._has_cli:
                self._submit(_Report(kind="session", session_id=self._session_id))

    def release(self, *, clear_resume: bool = True) -> None:
        self._emit_osc_release(clear_resume=clear_resume)
        if self._has_cli:
            self._submit(_Report(kind="release"))

    def flush(self, timeout: float = _FLUSH_TIMEOUT_S) -> None:
        """Wait for the worker to finish the reports queued so far."""
        if not self._has_cli:
            return
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._pending is not None or self._inflight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._cond.wait(remaining)

    def close(self, timeout: float = _FLUSH_TIMEOUT_S, *, clear_resume: bool = True) -> None:
        """Release the pane, deliver what is queued, and stop the worker."""
        with self._cond:
            if self._closed:
                return
        self.flush(timeout)
        self.release(clear_resume=clear_resume)
        self.flush(timeout)
        with self._cond:
            self._closed = True
            self._pending = _STOP
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)

    # -- OSC 7501 / 7577 ----------------------------------------------

    def _active_stream(self) -> TextIO | None:
        if not self._osc:
            return None
        if self._stream is not None:
            return self._stream
        return _default_terminal_stream()

    def _emit_osc_state(self, state: str, *, kind: str | None = None, message: str | None = None) -> None:
        if not self._osc:
            return
        with self._osc_lock:
            if not self._closed:
                _write_osc(
                    format_osc7501(state, app=AGENT, kind=kind, title=AGENT, message=message), self._active_stream()
                )

    def _emit_osc_resume(self, session_id: str) -> None:
        if not self._osc or not self._resume_token:
            return
        cwd = self._cwd
        if cwd is None:
            try:
                cwd = os.getcwd()
            except OSError:
                cwd = None
        with self._osc_lock:
            if not self._closed:
                seq = format_osc7577_resume([SESSION_COMMAND, "-r", session_id], token=self._resume_token, cwd=cwd)
                _write_osc(seq, self._active_stream())

    def _emit_osc_release(self, *, clear_resume: bool = True) -> None:
        if not self._osc:
            return
        with self._osc_lock:
            if self._closed:
                return
            stream = self._active_stream()
            _write_osc(format_osc7501("clear", app=AGENT), stream)
            if clear_resume and self._resume_token:
                _write_osc(format_osc7577_clear(), stream)

    # -- legacy CLI worker --------------------------------------------

    def _submit(self, report: _Report) -> None:
        with self._cond:
            if self._closed:
                return
            self._pending = report
            self._cond.notify_all()

    def _loop(self) -> None:
        while True:
            with self._cond:
                while self._pending is None:
                    self._cond.wait()
                item = self._pending
                self._pending = None
                if item is _STOP:
                    self._cond.notify_all()
                    return
                self._inflight = True
            try:
                argv = self._argv_for(item)
                if argv is not None:
                    self._runner(argv, _REPORT_TIMEOUT_S)
            except Exception:
                logger.debug("herdr report failed", exc_info=True)
            finally:
                with self._cond:
                    self._inflight = False
                    self._cond.notify_all()

    # -- legacy command lines -----------------------------------------

    def _next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def _base(self, method: str) -> list[str]:
        assert self._binary is not None and self._pane_id is not None
        return [self._binary, "pane", method, self._pane_id, "--source", SOURCE, "--agent", AGENT]

    def _argv_for(self, report: _Report) -> list[str] | None:
        if report.kind == "release":
            return [*self._base("release-agent"), "--seq", str(self._next_seq())]
        if report.kind == "session":
            session_id = report.session_id or self._session_id
            if not session_id:
                return None
            return [
                *self._base("report-agent-session"),
                "--seq",
                str(self._next_seq()),
                "--agent-session-id",
                session_id,
            ]
        if report.kind != "state":
            return None
        argv = [*self._base("report-agent"), "--state", report.state or "idle", "--seq", str(self._next_seq())]
        if report.message:
            argv += ["--message", report.message]
        session_id = report.session_id or self._session_id
        if session_id:
            argv += ["--agent-session-id", session_id]
            if self._supports_resume_argv():
                argv += ["--", SESSION_COMMAND, "-r", session_id]
        return argv

    def _supports_resume_argv(self) -> bool:
        """Herdr ignores the resume command before 0.9.2, and its CLI rejects it."""
        if self._resume_argv is None:
            assert self._binary is not None
            version = _parse_version(self._runner([self._binary, "--version"], _REPORT_TIMEOUT_S))
            self._resume_argv = version is not None and version >= _RESUME_MIN_VERSION
        return self._resume_argv


_reporter: HerdrReporter | None = None
_reporter_lock = threading.Lock()


def start(
    session_id: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    runner: Runner = _run,
    stream: TextIO | None = None,
) -> HerdrReporter | None:
    """Begin reporting to Herdr / OSC 7501 terminal; ``None`` outside supported terminals."""
    global _reporter
    with _reporter_lock:
        reporter = _reporter
        if reporter is None:
            active_env = os.environ if env is None else env
            legacy = detect(active_env)
            osc = detect_osc(active_env)
            if legacy is None and not osc:
                return None
            pane_id, binary = legacy if legacy is not None else (None, None)
            resume_token = (active_env.get(_OSC7577_TOKEN_ENV) or "").strip() or None
            if env is None and resume_token:
                os.environ.pop(_OSC7577_TOKEN_ENV, None)
            reporter = HerdrReporter(
                pane_id=pane_id, binary=binary, runner=runner, osc=osc, stream=stream, resume_token=resume_token
            )
            _reporter = reporter
    if session_id:
        reporter.set_session(session_id)
    return reporter


def get() -> HerdrReporter | None:
    return _reporter


def working(message: str | None = None) -> None:
    if (reporter := _reporter) is not None:
        reporter.working(message)


def idle(message: str | None = None) -> None:
    if (reporter := _reporter) is not None:
        reporter.idle(message)


def done(message: str | None = None) -> None:
    if (reporter := _reporter) is not None:
        reporter.done(message)


def error(message: str | None = None) -> None:
    if (reporter := _reporter) is not None:
        reporter.error(message)


def blocked(message: str | None = None, *, kind: str = "question") -> None:
    if (reporter := _reporter) is not None:
        reporter.blocked(message, kind=kind)


def session_changed(session_id: str | None) -> None:
    if (reporter := _reporter) is not None:
        reporter.set_session(session_id)


def stop(*, clear_resume: bool = True) -> None:
    """Release the pane and stop the worker thread."""
    global _reporter
    with _reporter_lock:
        reporter, _reporter = _reporter, None
    if reporter is not None:
        reporter.close(clear_resume=clear_resume)
