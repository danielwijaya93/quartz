"""Report quartz's state to the Herdr pane it runs in.

Herdr injects ``HERDR_ENV=1``, ``HERDR_PANE_ID``, ``HERDR_BIN_PATH`` and
``HERDR_SOCKET_PATH`` into every pane, and accepts state reports from the program
inside that pane (https://herdr.dev/docs/add-herdr-support/). This module is
quartz's implementation of that protocol: ``working``/``idle``/``blocked`` state,
the session reference so a restored pane reopens the same quartz session, and a
release when quartz exits.

Outside Herdr every entry point is a no-op. Inside Herdr every report is
best-effort: a one-slot queue keeps only the newest state, a daemon thread runs
the ``herdr`` CLI with a short timeout, and failures are ignored.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

logger = logging.getLogger(__name__)

SOURCE = "quartz"
AGENT = "quartz"
SESSION_COMMAND = "quartz"

_REPORT_TIMEOUT_S = 1.0
_FLUSH_TIMEOUT_S = 2.0
#: Herdr only reads ``resume_argv`` (the ``--`` command tail) from 0.9.2 on.
_RESUME_MIN_VERSION = (0, 9, 2)

#: ``argv``, ``timeout`` -> stdout when the command succeeded, else ``None``.
Runner = Callable[[Sequence[str], float], str | None]


def _run(argv: Sequence[str], timeout: float) -> str | None:
    """Run one herdr CLI call; ``None`` on any failure, never raises."""
    try:
        proc = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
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


def detect(env: Mapping[str, str] | None = None) -> tuple[str, str] | None:
    """Return ``(pane_id, herdr_binary)`` when running inside a Herdr pane."""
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


class HerdrReporter:
    """Latest-wins Herdr state reporter backed by one daemon thread."""

    def __init__(
        self,
        *,
        pane_id: str,
        binary: str,
        runner: Runner = _run,
    ) -> None:
        self._pane_id = pane_id
        self._binary = binary
        self._runner = runner
        self._session_id: str | None = None
        self._seq = int(time.time() * 1000) * 1000
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending: _Report | None = None
        self._inflight = False
        self._closed = False
        self._resume_argv: bool | None = None
        self._thread = threading.Thread(target=self._loop, name="quartz-herdr", daemon=True)
        self._thread.start()

    # -- reports -------------------------------------------------------

    def working(self, message: str | None = None) -> None:
        self._submit(_Report(kind="state", state="working", message=message))

    def idle(self, message: str | None = None) -> None:
        self._submit(_Report(kind="state", state="idle", message=message))

    def blocked(self, message: str | None = None) -> None:
        self._submit(_Report(kind="state", state="blocked", message=message))

    def set_session(self, session_id: str | None) -> None:
        """Record (and report) the quartz session this pane should reopen."""
        self._session_id = session_id or None
        if self._session_id:
            self._submit(_Report(kind="session", session_id=self._session_id))

    def release(self) -> None:
        self._submit(_Report(kind="release"))

    def flush(self, timeout: float = _FLUSH_TIMEOUT_S) -> None:
        """Wait for the worker to finish the reports queued so far."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._pending is not None or self._inflight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._cond.wait(remaining)

    def close(self, timeout: float = _FLUSH_TIMEOUT_S) -> None:
        """Release the pane, deliver what is queued, and stop the worker."""
        with self._cond:
            if self._closed:
                return
        self.flush(timeout)
        self.release()
        self.flush(timeout)
        with self._cond:
            self._closed = True
            self._pending = _STOP
            self._cond.notify_all()
        self._thread.join(timeout)

    # -- worker --------------------------------------------------------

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

    # -- command lines -------------------------------------------------

    def _next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def _base(self, method: str) -> list[str]:
        return [self._binary, "pane", method, self._pane_id, "--source", SOURCE, "--agent", AGENT]

    def _argv_for(self, report: _Report) -> list[str] | None:
        if report.kind == "release":
            return [*self._base("release-agent"), "--seq", str(self._next_seq())]
        if report.kind == "session":
            session_id = report.session_id or self._session_id
            if not session_id:
                return None
            return [*self._base("report-agent-session"), "--seq", str(self._next_seq()), "--agent-session-id", session_id]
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
) -> HerdrReporter | None:
    """Begin reporting to the surrounding Herdr pane; ``None`` outside Herdr."""
    global _reporter
    with _reporter_lock:
        reporter = _reporter
        if reporter is None:
            detected = detect(env)
            if detected is None:
                return None
            pane_id, binary = detected
            reporter = HerdrReporter(pane_id=pane_id, binary=binary, runner=runner)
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


def blocked(message: str | None = None) -> None:
    if (reporter := _reporter) is not None:
        reporter.blocked(message)


def session_changed(session_id: str | None) -> None:
    if (reporter := _reporter) is not None:
        reporter.set_session(session_id)


def stop() -> None:
    """Release the pane and stop the worker thread."""
    global _reporter
    with _reporter_lock:
        reporter, _reporter = _reporter, None
    if reporter is not None:
        reporter.close()
