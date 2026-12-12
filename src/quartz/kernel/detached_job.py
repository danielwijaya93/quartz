"""Supervisor for detached bash jobs; outlives the spawning Quartz session.

Run as ``python -m quartz.kernel.detached_job <job_dir>`` in its own session.
Reads ``command.txt``/``meta.json`` from the job dir, runs the command through
``BashHandle`` (timeout enforcement + output streaming to ``output.log``), and
writes ``result.json`` on exit so any later session can poll/wait/kill the job.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import signal
import time
from pathlib import Path
from typing import Any

from quartz.kernel.bash_jobs import BashHandle

__all__ = ["main"]


def _write_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(path)


async def _amain(job_dir: Path) -> int:
    meta_path = job_dir / "meta.json"
    meta: dict[str, Any] = {}
    if meta_path.is_file():
        with contextlib.suppress(Exception):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
    command = (job_dir / "command.txt").read_text(encoding="utf-8")
    result_path = job_dir / "result.json"

    def _on_done(handle: BashHandle) -> None:
        res = handle._result
        if res is None:
            return
        _write_atomic(
            result_path,
            {
                "exit_code": res.exit_code,
                "duration": res.duration,
                "timed_out": res.timed_out,
                "pid": handle.pid,
                "finished_at": time.time(),
            },
        )

    handle = BashHandle(
        command,
        timeout=meta.get("timeout"),
        started_cell_id=None,
        on_done_callback=_on_done,
        cwd=meta.get("cwd"),
        output_path=job_dir / "output.log",
    )
    (job_dir / "child.pid").write_text(str(handle.pid), encoding="utf-8")

    loop = asyncio.get_running_loop()

    def _terminate() -> None:
        handle.kill(signal.SIGTERM, grace=3.0)

    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _terminate)
    await handle
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="quartz.kernel.detached_job")
    parser.add_argument("job_dir", type=Path)
    args = parser.parse_args(argv)
    return asyncio.run(_amain(args.job_dir))


if __name__ == "__main__":
    raise SystemExit(main())
