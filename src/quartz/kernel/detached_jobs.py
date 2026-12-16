"""On-disk registry for detached bash jobs supervised by independent processes.

Each job lives in ``~/.quartz/background-jobs/<id>/`` with ``meta.json``,
``command.txt``, ``output.log``, ``child.pid`` and a ``result.json`` written
by the supervisor (``quartz.kernel.detached_job``) on exit. Any later Quartz
session can poll, wait, read output, or kill the job from these files.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

__all__ = ["DetachedJobRegistry", "normalize_check_every"]

type _Detached = tuple[Path, dict[str, Any]]
type _SpawnSpec = Callable[[str], "tuple[list[str] | None, dict[str, str]]"]

MAX_OUTPUT_READ_BYTES = 2 * 1024 * 1024


def normalize_check_every(value: Any) -> float | None:
    """Return a positive tick interval in seconds, or None for completion-only watching."""
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


class DetachedJobRegistry:
    """Start and inspect detached jobs whose supervisor outlives the session."""

    def __init__(self, spawn_spec: _SpawnSpec) -> None:
        self._spawn_spec = spawn_spec

    def _root(self) -> Path:
        override = os.environ.get("QUARTZ_BG_JOBS_DIR", "").strip()
        base = (
            Path(override).expanduser()
            if override
            else Path.home() / ".quartz" / "background-jobs"
        )
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _prune_old_finished(self, max_age_s: float = 7 * 86_400) -> None:
        """Best-effort cleanup of finished detached job directories older than `max_age_s`."""
        import shutil

        cutoff = time.time() - max_age_s
        root = self._root()
        with contextlib.suppress(OSError):
            for child in root.iterdir():
                if not child.is_dir():
                    continue
                res_file = child / "result.json"
                if not res_file.is_file():
                    continue
                try:
                    if res_file.stat().st_mtime < cutoff:
                        shutil.rmtree(child, ignore_errors=True)
                except OSError:
                    continue

    def _metas(self) -> list[_Detached]:
        out: list[_Detached] = []
        for child in sorted(self._root().iterdir()):
            meta_path = child / "meta.json"
            if not child.is_dir() or not meta_path.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(meta, dict) and meta.get("pid"):
                out.append((child, meta))
        return out

    def find(self, pid: int) -> _Detached | None:
        for job_dir, meta in self._metas():
            if int(meta["pid"]) == pid:
                return job_dir, meta
        return None

    @staticmethod
    def read_result(job_dir: Path) -> dict[str, Any] | None:
        path = job_dir / "result.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def tail(job_dir: Path, n: int = 50) -> str:
        """Read the last `n` lines of `output.log` by seeking near EOF."""
        if n <= 0:
            return ""
        path = job_dir / "output.log"
        if not path.is_file():
            return ""
        try:
            size = path.stat().st_size
            if size == 0:
                return ""
            chunk_size = min(size, max(65_536, n * 512))
            with path.open("rb") as fh:
                while True:
                    pos = max(0, size - chunk_size)
                    fh.seek(pos)
                    raw = fh.read()
                    lines = raw.decode("utf-8", errors="replace").splitlines(keepends=True)
                    if pos == 0 or len(lines) > n:
                        return "".join(lines[-n:])
                    chunk_size = min(size, chunk_size * 4)
        except OSError:
            return ""

    @staticmethod
    def output(job_dir: Path, max_bytes: int = MAX_OUTPUT_READ_BYTES) -> str:
        path = job_dir / "output.log"
        if not path.is_file():
            return ""
        try:
            size = path.stat().st_size
            if size == 0:
                return ""
            if max_bytes > 0 and size > max_bytes:
                with path.open("rb") as fh:
                    fh.seek(size - max_bytes)
                    raw = fh.read(max_bytes)
                tail_text = raw.decode("utf-8", errors="replace")
                return (
                    f"[output.log is {size:,} bytes; showing last {max_bytes:,} bytes]\n"
                    f"{tail_text}"
                )
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        # A zombie still answers kill(pid, 0) but is dead. Linux exposes state in /proc.
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            state = stat[stat.rindex(")") + 2 :].split(" ", 1)[0]
            return state != "Z"
        except (OSError, ValueError, IndexError):
            return True

    @staticmethod
    def is_alive(job_dir: Path, meta: dict[str, Any]) -> bool:
        if DetachedJobRegistry._pid_alive(int(meta["pid"])):
            return True
        child_file = job_dir / "child.pid"
        if child_file.is_file():
            with contextlib.suppress(OSError, ValueError):
                return DetachedJobRegistry._pid_alive(
                    int(child_file.read_text(encoding="utf-8").strip())
                )
        return False

    def _alive(self, job_dir: Path, meta: dict[str, Any]) -> bool:
        return self.is_alive(job_dir, meta)

    def signal(self, job_dir: Path, meta: dict[str, Any], sig: int) -> bool:
        if self.read_result(job_dir) is not None:
            return False
        signaled = False
        targets = [int(meta["pid"])]
        child_file = job_dir / "child.pid"
        if child_file.is_file():
            with contextlib.suppress(OSError, ValueError):
                targets.append(int(child_file.read_text(encoding="utf-8").strip()))
        for target in targets:
            try:
                os.killpg(target, sig)
                signaled = True
            except (ProcessLookupError, PermissionError, OSError):
                continue
        return signaled

    async def wait(self, det: _Detached) -> dict[str, Any]:
        job_dir, meta = det
        started = float(meta.get("started_at") or time.time())
        while True:
            res = self.read_result(job_dir)
            if res is not None:
                return {
                    "exit_code": int(res.get("exit_code", -1)),
                    "output": self.output(job_dir),
                    "duration": float(res.get("duration", 0.0)),
                    "timed_out": bool(res.get("timed_out", False)),
                    "dropped_lines": 0,
                }
            if not self._alive(job_dir, meta):
                res = self.read_result(job_dir)
                if res is not None:
                    return {
                        "exit_code": int(res.get("exit_code", -1)),
                        "output": self.output(job_dir),
                        "duration": float(res.get("duration", 0.0)),
                        "timed_out": bool(res.get("timed_out", False)),
                        "dropped_lines": 0,
                    }
                return {
                    "exit_code": -1,
                    "output": self.output(job_dir),
                    "duration": max(0.0, time.time() - started),
                    "timed_out": False,
                    "dropped_lines": 0,
                }
            await asyncio.sleep(0.05)

    async def akill(self, det: _Detached, *, sig: int, grace: float) -> bool:
        job_dir, meta = det
        if not self.signal(job_dir, meta, sig):
            return False
        deadline = time.monotonic() + grace + 1.0
        while time.monotonic() < deadline:
            if self.read_result(job_dir) is not None or not self._alive(job_dir, meta):
                return True
            await asyncio.sleep(0.05)
        import signal as _signal

        self.signal(job_dir, meta, _signal.SIGKILL)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if self.read_result(job_dir) is not None or not self._alive(job_dir, meta):
                break
            await asyncio.sleep(0.05)
        return True

    def running_detached(self) -> list[tuple[Path, dict[str, Any]]]:
        """Detached jobs with no ``result.json`` whose supervisor/child is still alive."""
        return [
            (job_dir, meta)
            for job_dir, meta in self._metas()
            if self.read_result(job_dir) is None and self._alive(job_dir, meta)
        ]

    def running_entries(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for _job_dir, meta in self.running_detached():
            started = float(meta.get("started_at") or time.time())
            out.append(
                {
                    "pid": int(meta["pid"]),
                    "command": str(meta.get("command", "")),
                    "elapsed_s": max(0.0, time.time() - started),
                    "started_at": started,
                    "kind": "bash-detached",
                    "status": "running",
                    "cwd": str(meta.get("cwd", "")),
                    "check_every": normalize_check_every(meta.get("check_every")),
                }
            )
        return out

    def finished_entries(self, limit: int = 20) -> list[dict[str, Any]]:
        """Recently finished detached jobs (newest-first, up to *limit*)."""
        out: list[dict[str, Any]] = []
        for job_dir, meta in self._metas():
            res = self.read_result(job_dir)
            if res is None:
                continue
            started = float(meta.get("started_at") or 0.0)
            duration = float(res.get("duration") or 0.0)
            exit_code = int(res.get("exit_code", -1))
            timed_out = bool(res.get("timed_out", False))
            status = "timed_out" if timed_out else ("done" if exit_code == 0 else "failed")
            out.append(
                {
                    "pid": int(meta["pid"]),
                    "command": str(meta.get("command", "")),
                    "elapsed_s": duration,
                    "duration": duration,
                    "started_at": started,
                    "kind": "bash-detached",
                    "status": status,
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                    "cwd": str(meta.get("cwd", "")),
                    "check_every": normalize_check_every(meta.get("check_every")),
                }
            )
        out.sort(key=lambda item: float(item.get("started_at") or 0.0), reverse=True)
        return out[: max(0, limit)]

    def start(
        self,
        command: str,
        *,
        timeout: float | None,
        cwd: Path,
        extra_env: dict[str, str] | None = None,
        check_every: float | None = None,
    ) -> dict[str, Any]:
        self._prune_old_finished()
        _, env = self._spawn_spec(command)
        if extra_env:
            env = {**env, **extra_env}
        job_dir = self._root() / uuid.uuid4().hex[:12]
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "command.txt").write_text(command, encoding="utf-8")
        meta: dict[str, Any] = {
            "id": job_dir.name,
            "pid": None,
            "command": command,
            "cwd": str(cwd),
            "started_at": time.time(),
            "timeout": timeout,
            "detached": True,
            "check_every": normalize_check_every(check_every),
        }
        meta_path = job_dir / "meta.json"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        log_path = job_dir / "output.log"
        log_path.touch(exist_ok=True)
        log_fh = log_path.open("ab")
        try:
            proc = subprocess.Popen(
                [sys.executable, "-m", "quartz.kernel.detached_job", str(job_dir)],
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            log_fh.close()
        meta["pid"] = proc.pid
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        # Reap the supervisor when it exits so it never lingers as a zombie.
        threading.Thread(target=proc.wait, daemon=True).start()
        return {
            "pid": proc.pid,
            "command": command,
            "detached": True,
            "job_id": job_dir.name,
            "check_every": meta["check_every"],
        }
