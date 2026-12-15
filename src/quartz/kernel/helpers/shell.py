"""Synchronous shell helper for quick (<10s) commands."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from pathlib import Path


class RunResult:
    """Result of ``run()``: full stdout and stderr, never silently dropped."""

    __slots__ = ("command", "duration", "exit_code", "output", "stderr", "stdout", "timed_out")

    def __init__(
        self,
        command: str,
        exit_code: int,
        stdout: str,
        stderr: str,
        output: str,
        duration: float,
        timed_out: bool = False,
    ) -> None:
        self.command = command
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.output = output
        self.duration = duration
        self.timed_out = timed_out

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def __str__(self) -> str:
        """Print the output itself, with a failure trailer only when it failed."""
        if self.ok:
            return self.output
        if self.timed_out:
            return f"{self.output.rstrip(chr(10))}\n[timed out after {self.duration:.1f}s]"
        return f"{self.output.rstrip(chr(10))}\n[exit {self.exit_code}]"

    def __repr__(self) -> str:
        status = "timeout" if self.timed_out else f"exit={self.exit_code}"
        preview = self.output[:160].replace("\n", " | ")
        more = "..." if len(self.output) > 160 else ""
        return f"<run {status} {self.duration:.2f}s> {preview}{more}"


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    """Kill the child and everything it spawned (``shell=True`` leaves grandchildren)."""
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        with contextlib.suppress(OSError):
            proc.kill()


def run(
    command: str,
    cwd: str | Path | None = None,
    timeout: float = 30,
    check: bool = False,
    env: dict[str, str] | None = None,
) -> RunResult:
    """Run a quick (<10s) synchronous shell command with combined stdout+stderr and exit code."""
    started = time.monotonic()
    proc = subprocess.Popen(
        command,
        shell=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        process_group=0 if os.name == "posix" else None,
    )
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out, err = "", ""
    duration = time.monotonic() - started
    out = out or ""
    err = err or ""
    combined = out + err if (out.endswith("\n") or not out) else out + "\n" + err
    code = -1 if timed_out else (proc.returncode if proc.returncode is not None else -1)
    result = RunResult(
        command=command,
        exit_code=code,
        stdout=out,
        stderr=err,
        output=combined,
        duration=duration,
        timed_out=timed_out,
    )
    if check and not result.ok:
        raise RuntimeError(
            f"command failed ({'timeout' if timed_out else f'exit {code}'}) after "
            f"{duration:.1f}s: {command}\n{err.strip() or out.strip()[-2000:]}"
        )
    return result
