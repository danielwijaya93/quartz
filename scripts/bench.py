"""Repeatable microbenchmark suite for Quartz core hot paths.

Run with:
    uv run python scripts/bench.py
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _bench_cli() -> dict[str, float]:
    out: dict[str, float] = {}
    for flag in ("--version", "--help"):
        runs: list[float] = []
        for _ in range(3):
            t0 = time.perf_counter()
            subprocess.run([sys.executable, "-m", "quartz", flag], capture_output=True, check=True)
            runs.append((time.perf_counter() - t0) * 1000)
        runs.sort()
        out[f"cli_{flag.lstrip('-')}"] = runs[len(runs) // 2]
    return out


def _bench_tui_import() -> float:
    runs: list[float] = []
    for _ in range(3):
        t0 = time.perf_counter()
        subprocess.run(
            [sys.executable, "-c", "import quartz.tui.textual_dock"],
            capture_output=True,
            check=True,
        )
        runs.append((time.perf_counter() - t0) * 1000)
    runs.sort()
    return runs[len(runs) // 2]


async def _bench_kernel() -> dict[str, float]:
    from quartz.kernel.client import KernelClient
    from quartz.kernel.inprocess import InProcessKernel

    out: dict[str, float] = {}
    with tempfile.TemporaryDirectory() as td:
        cwd = Path(td)
        kc = KernelClient(cwd=cwd)
        try:
            t0 = time.perf_counter()
            await kc.exec_cell("1 + 1")
            out["kernel_cold_ms"] = (time.perf_counter() - t0) * 1000

            # Let warm pool replenish if needed, then measure a 10-cell burst.
            t0 = time.perf_counter()
            for i in range(10):
                res = await kc.exec_cell(f"{i} + {i}")
                assert res.ok, res.stderr
            out["kernel_burst10_avg_ms"] = (time.perf_counter() - t0) * 1000 / 10
        finally:
            kc.close()

        ik = InProcessKernel(cwd=cwd)
        try:
            await ik.exec_cell("1 + 1")
            t0 = time.perf_counter()
            for i in range(10):
                res = await ik.exec_cell(f"{i} + {i}")
                assert res.ok, res.stderr
            out["inprocess_burst10_avg_ms"] = (time.perf_counter() - t0) * 1000 / 10
        finally:
            ik.close()
    return out


def _bench_session_index() -> dict[str, float]:
    from quartz.core.session import Session
    from quartz.core.session_index import SessionIndex
    from quartz.storage import QuartzDB

    with tempfile.TemporaryDirectory() as td:
        sdir = Path(td)
        for i in range(50):
            s = Session.create(sdir, sessions_dir=sdir)
            msgs = []
            for j in range(10):
                msgs.append({"role": "user", "content": f"message {i} {j} about python performance and refactoring"})
                msgs.append({"role": "assistant", "content": f"reply {i} {j} with detailed analysis and code"})
            s.save_messages(msgs)

        db = QuartzDB(sdir / "index.db")
        idx = SessionIndex(db)
        try:
            t0 = time.perf_counter()
            idx.sync_dir(sdir)
            t1 = time.perf_counter()
            idx.sync_dir(sdir)
            t2 = time.perf_counter()
            hits = idx.search(sdir, "performance refactoring", limit=20)
            t3 = time.perf_counter()
            assert len(hits) > 0
            return {
                "session_index_initial_sync_ms": (t1 - t0) * 1000,
                "session_index_resync_ms": (t2 - t1) * 1000,
                "session_index_search_ms": (t3 - t2) * 1000,
            }
        finally:
            db.close()


def main() -> None:
    results: dict[str, float] = {}
    results.update(_bench_cli())
    results["tui_import_ms"] = _bench_tui_import()
    results.update(asyncio.run(_bench_kernel()))
    results.update(_bench_session_index())

    print("=== Quartz Benchmark Results ===")
    for k, v in results.items():
        print(f"  {k:32s}: {v:8.2f} ms")


if __name__ == "__main__":
    main()
