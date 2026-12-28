"""Micro-benchmark for the per-cell compile/auto-import hot path.

Run: `uv run python benchmarks/kernel_exec_cell.py`
Prints median microseconds per operation over repeated batches.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import pathlib
import statistics
import time

from quartz.kernel.exec_cell import _auto_import_for_ast, _compile_cell, eval_cell
from quartz.kernel.pycheck import check_python_source

_NS: dict[str, object] = {"__builtins__": __builtins__}
_NS.update({f"helper_{i}": object() for i in range(120)})
_BIG = "\n".join([f"v{i} = len(str({i}))" for i in range(50)]) + "\nprint(v49)"
_SMALL = "x = len([1,2,3])\nx+1"


def _median_us(fn, n: int) -> float:
    fn()
    samples = []
    for _ in range(5):
        start = time.perf_counter()
        for _ in range(n):
            fn()
        samples.append((time.perf_counter() - start) / n * 1e6)
    return statistics.median(samples)


async def _run(code: str, n: int) -> None:
    with contextlib.redirect_stdout(io.StringIO()):
        for _ in range(n):
            await eval_cell(cell_id="c1", code=code, namespace=dict(_NS), base_cwd=pathlib.Path("."))


def main() -> None:
    print(f"compile_big   {_median_us(lambda: _compile_cell(_BIG, 'c1'), 500):8.1f} us")
    print(f"compile_small {_median_us(lambda: _compile_cell(_SMALL, 'c1'), 2000):8.1f} us")
    print(
        f"autoimport_big {_median_us(lambda: _auto_import_for_ast(_compile_cell(_BIG, 'c1')[0], _BIG, dict(_NS)), 500):8.1f} us"
    )
    print(f"check_py_big  {_median_us(lambda: check_python_source(pathlib.Path('x.py'), _BIG), 500):8.1f} us")
    for label, code, n in (("eval_big", _BIG, 200), ("eval_small", _SMALL, 500)):
        samples = []
        for _ in range(5):
            start = time.perf_counter()
            asyncio.run(_run(code, n))
            samples.append((time.perf_counter() - start) / n * 1e6)
        print(f"{label:<13} {statistics.median(samples):8.1f} us/cell")


if __name__ == "__main__":
    main()
