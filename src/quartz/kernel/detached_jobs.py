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

__all__ = ["DetachedJobRegistry"]

type _Detached = tuple[Path, dict[str, Any]]
type _SpawnSpec = Callable[[str], "tuple[list[str] | None, dict[str, str]]"]

MAX_OUTPUT_READ_BYTES = 2 * 1024 * 1024


def _write_atomic_text(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class DetachedJobRegistry:
    """Start and inspect detached jobs whose supervisor outlives the session."""

    def __init__(self, spawn_spec: _SpawnSpec) -> None:
        self._spawn_spec = spawn_spec
        self._metas_cache_key: tuple[Path, int, int] | None = None
        self._metas_cache_ts: float = 0.0
        self._metas_cache: list[_Detached] = []

    def _root(self) -> Path:
        override = os.environ.get("QUARTZ_BG_JOBS_DIR", "").strip()
        base = Path(override).expanduser() if override else Path.home() / ".quartz" / "background-jobs"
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
        root = self._root()
        try:
            dir_mtime_ns = root.stat().st_mtime_ns
            children = sorted(root.iterdir())
        except OSError:
            return []
        now = time.monotonic()
        cache_key = (root, dir_mtime_ns, len(children))
        if self._metas_cache_key == cache_key and (now - self._metas_cache_ts) < 0.5:
            return list(self._metas_cache)
        out: list[_Detached] = []
        incomplete = False
        for child in children:
            if not child.is_dir():
                continue
            meta_path = child / "meta.json"
            if not meta_path.is_file():
                incomplete = True
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except OSError, ValueError:
                incomplete = True
                continue
            if isinstance(meta, dict) and meta.get("pid"):
                out.append((child, meta))
            else:
                incomplete = True
        if not incomplete:
            self._metas_cache_key = cache_key
            self._metas_cache_ts = now
            self._metas_cache = out
        else:
            self._metas_cache_key = None
        return list(out)

    def find(self, pid: int, *, session_id: str | None = None) -> _Detached | None:
        matches = [
            (job_dir, meta)
            for job_dir, meta in self._metas()
            if int(meta["pid"]) == pid and self._matches_session(meta, session_id)
        ]
        if not matches:
            return None
        if len(matches) == 1:
            return matches[0]
        matches.sort(
            key=lambda pair: (
                self.read_result(pair[0]) is None and self.is_alive(pair[0], pair[1]),
                float(pair[1].get("started_at") or 0.0),
            ),
            reverse=True,
        )
        return matches[0]

    @staticmethod
    def read_result(job_dir: Path) -> dict[str, Any] | None:
        path = job_dir / "result.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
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
                return f"[output.log is {size:,} bytes; showing last {max_bytes:,} bytes]\n{tail_text}"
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
        except OSError, ValueError, IndexError:
            return True

    @staticmethod
    def is_alive(job_dir: Path, meta: dict[str, Any]) -> bool:
        if DetachedJobRegistry._pid_alive(int(meta["pid"])):
            return True
        child_file = job_dir / "child.pid"
        if child_file.is_file():
            with contextlib.suppress(OSError, ValueError):
                return DetachedJobRegistry._pid_alive(int(child_file.read_text(encoding="utf-8").strip()))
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
            except ProcessLookupError, PermissionError, OSError:
                continue
        return signaled

    async def wait(self, det: _Detached) -> dict[str, Any]:
        job_dir, meta = det
        started = float(meta.get("started_at") or time.time())
        delay = 0.05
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
            await asyncio.sleep(delay)
            delay = min(0.5, delay * 1.5)

    async def akill(self, det: _Detached, *, sig: int, grace: float) -> bool:
        job_dir, meta = det
        if not self.signal(job_dir, meta, sig):
            return False
        deadline = time.monotonic() + grace + 1.0
        delay = 0.05
        while time.monotonic() < deadline:
            if self.read_result(job_dir) is not None or not self._alive(job_dir, meta):
                return True
            await asyncio.sleep(delay)
            delay = min(0.5, delay * 1.5)
        import signal as _signal

        self.signal(job_dir, meta, _signal.SIGKILL)
        deadline = time.monotonic() + 1.0
        delay = 0.05
        while time.monotonic() < deadline:
            if self.read_result(job_dir) is not None or not self._alive(job_dir, meta):
                break
            await asyncio.sleep(delay)
            delay = min(0.5, delay * 1.5)
        return True

    @staticmethod
    def _matches_session(meta: dict[str, Any], session_id: str | None) -> bool:
        if session_id is None:
            return True
        return meta.get("session_id") == session_id

    def running_count(self, session_id: str | None = None) -> int:
        """Count running detached jobs without materializing metadata dicts."""
        count = 0
        for job_dir, meta in self._metas():
            if (
                self._matches_session(meta, session_id)
                and not (job_dir / "result.json").is_file()
                and self._alive(job_dir, meta)
            ):
                count += 1
        return count

    def running_detached(self, session_id: str | None = None) -> list[tuple[Path, dict[str, Any]]]:
        """Detached jobs with no ``result.json`` whose supervisor/child is still alive."""
        return [
            (job_dir, meta)
            for job_dir, meta in self._metas()
            if self._matches_session(meta, session_id)
            and self.read_result(job_dir) is None
            and self._alive(job_dir, meta)
        ]

    def running_entries(self, session_id: str | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for _job_dir, meta in self.running_detached(session_id=session_id):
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
                }
            )
        return out

    def finished_entries(self, limit: int = 20, session_id: str | None = None) -> list[dict[str, Any]]:
        """Recently finished detached jobs (newest-first, up to *limit*)."""
        out: list[dict[str, Any]] = []
        for job_dir, meta in self._metas():
            if not self._matches_session(meta, session_id):
                continue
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
        session_id: str | None = None,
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
        }
        if session_id:
            meta["session_id"] = session_id
        meta_path = job_dir / "meta.json"
        _write_atomic_text(meta_path, json.dumps(meta))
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
        _write_atomic_text(meta_path, json.dumps(meta))
        # Reap the supervisor when it exits so it never lingers as a zombie.
        threading.Thread(target=proc.wait, daemon=True).start()
        return {
            "pid": proc.pid,
            "command": command,
            "detached": True,
            "job_id": job_dir.name,
        }
