"""Single-cell evaluation for the stateless kernel worker.

Compiles and evaluates one cell in a namespace built by the worker,
captures stdout/stderr/images/files through context vars, applies the
auto-import rule for bare stdlib names, and formats the `exec_result`
frame. Job draining after a headless cell is delegated to `JobOps`.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import contextlib
import importlib
import io
import os
import re
import symtable
import sys
import warnings
from collections.abc import Awaitable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from quartz.kernel.bash_jobs import MAX_OUTPUT_CHARS
from quartz.kernel.bash_jobs import spill_or_truncate as _spill_or_truncate
from quartz.kernel.helpers import _FILES_VAR, _IMAGES_VAR
from quartz.kernel.host_channel import bind_cell_output, bind_cell_scope, unbind_cell_output, unbind_cell_scope
from quartz.kernel.pycheck import (
    AUTO_IMPORT_BLOCKLIST as _AUTO_IMPORT_BLOCKLIST,
)
from quartz.kernel.pycheck import (
    LAZY_STDLIB_SYMBOLS as _LAZY_STDLIB_SYMBOLS,
)
from quartz.kernel.pycheck import (
    dotted_chains as _dotted_chains,
)
from quartz.kernel.pycheck import (
    unresolved_global_names,
)

if TYPE_CHECKING:
    from quartz.kernel.jobs import JobOps

MAX_REPR_CHARS = 24_000

__all__ = ["MAX_OUTPUT_CHARS", "MAX_REPR_CHARS", "eval_cell", "result_frame"]


def _auto_import_for_ast(tree: ast.AST, code: str, namespace: dict[str, Any]) -> None:
    allowed = frozenset(namespace) | frozenset(dir(builtins))
    try:
        unbound = unresolved_global_names(
            symtable.symtable(code, "<ipython>", "exec"), allowed
        )
    except SyntaxError:
        return
    if not unbound:
        return
    for parts in _dotted_chains(tree):
        root = parts[0]
        if root not in unbound or root in _AUTO_IMPORT_BLOCKLIST or root not in sys.stdlib_module_names:
            continue
        for end in range(len(parts), 0, -1):
            try:
                imported = importlib.import_module(".".join(parts[:end]))
            except ImportError:
                continue
            if end < len(parts) and not hasattr(imported, parts[end]):
                break
            mod = sys.modules.get(root)
            if mod is not None:
                namespace[root] = mod
                unbound.discard(root)
            break
    for sym_name in list(unbound):
        if sym_name not in _LAZY_STDLIB_SYMBOLS:
            continue
        mod_path, attr_name = _LAZY_STDLIB_SYMBOLS[sym_name]
        with contextlib.suppress(ImportError, AttributeError):
            namespace[sym_name] = getattr(importlib.import_module(mod_path), attr_name)


def _last_expr_key(cell_id: str) -> str:
    safe_cid = re.sub(r"[^A-Za-z0-9_]", "_", cell_id or "cell")
    return f"__last_expr_{safe_cid}__"


def _compile_cell(code: str, cell_id: str) -> tuple[Any, bool, str]:
    """Parse *code*, rewrite a trailing expression to capture its value."""
    tree = ast.parse(code, "<ipython>", "exec")
    key = _last_expr_key(cell_id)
    has_trailing_expr = bool(tree.body and isinstance(tree.body[-1], ast.Expr))
    if has_trailing_expr:
        last_expr = tree.body[-1]
        assert isinstance(last_expr, ast.Expr)
        tree.body[-1] = ast.Assign(
            targets=[ast.Name(id=key, ctx=ast.Store())], value=last_expr.value
        )
        ast.fix_missing_locations(tree)
    compiled = compile(tree, "<ipython>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    return compiled, has_trailing_expr, key


def result_frame(
    *,
    cell_id: str,
    ok: bool,
    stdout: str,
    stderr: str,
    result_repr: str | None,
    images: list[dict[str, str]],
    files: list[dict[str, Any]],
    running: int,
) -> dict[str, Any]:
    return {
        "type": "exec_result",
        "id": cell_id,
        "ok": ok,
        "stdout": _spill_or_truncate(stdout, MAX_OUTPUT_CHARS, "stdout", cell_id),
        "stderr": _spill_or_truncate(stderr, MAX_OUTPUT_CHARS, "stderr", cell_id),
        "result": result_repr,
        "images": images,
        "files": files,
        "running_bash": running,
    }


async def eval_cell(
    *,
    cell_id: str,
    code: str,
    namespace: dict[str, Any],
    base_cwd: Path,
    headless: bool,
    host_bash: bool,
    inline_wait_s: float | None,
    jobs: JobOps,
    on_enter: Any = None,
    on_exit: Any = None,
) -> dict[str, Any]:
    """Evaluate one cell in *namespace*; returns the `exec_result` frame."""
    os.chdir(base_cwd)
    stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
    cell_images: list[dict[str, str]] = []
    cell_files: list[dict[str, Any]] = []
    result_repr: str | None = None
    ok = True
    if on_enter is not None:
        on_enter(cell_id)
    try:
        with warnings.catch_warnings(record=True) as syntax_warnings:
            warnings.simplefilter("always", category=SyntaxWarning)
            compiled, has_trailing_expr, last_expr_key = _compile_cell(code, cell_id)
            _auto_import_for_ast(ast.parse(code, "<ipython>", "exec"), code, namespace)
            tok = bind_cell_output(stdout_buf, stderr_buf)
            tok_cid = bind_cell_scope(cell_id)
            tok_img = _IMAGES_VAR.set(cell_images)
            tok_files = _FILES_VAR.set(cell_files)
            try:
                coro = eval(compiled, namespace, namespace)
                if isinstance(coro, Awaitable):
                    await coro
                if has_trailing_expr and last_expr_key in namespace:
                    val = namespace.pop(last_expr_key)
                    if val is not None:
                        result_repr = _spill_or_truncate(repr(val), MAX_REPR_CHARS, "result", cell_id)
                if headless and not host_bash:
                    await jobs.run_cell_jobs_inline(cell_id, stdout_buf, inline_wait_s)
            finally:
                unbind_cell_scope(tok_cid)
                unbind_cell_output(tok)
                _IMAGES_VAR.reset(tok_img)
                _FILES_VAR.reset(tok_files)
            for w in syntax_warnings:
                if issubclass(w.category, SyntaxWarning):
                    stderr_buf.write(f"<ipython>:{w.lineno}: {w.category.__name__}: {w.message}\n")
    except KeyboardInterrupt:
        ok = False
        stderr_buf.write("KeyboardInterrupt: cell execution interrupted\n")
    except asyncio.CancelledError:
        ok = False
        stderr_buf.write("KeyboardInterrupt: cell execution cancelled\n")
    except BaseException as exc:
        import traceback

        ok = False
        stderr_buf.write(traceback.format_exc())
        if isinstance(exc, ModuleNotFoundError):
            venv_py = base_cwd / ".venv" / "bin" / "python"
            if venv_py.exists() and str(venv_py) != sys.executable:
                stderr_buf.write(
                    "[hint] Project .venv detected at .venv/bin/python; "
                    "run project scripts/tests via run('.venv/bin/python ...') or uv run.\n"
                )
    finally:
        if on_exit is not None:
            on_exit(cell_id)
    return result_frame(
        cell_id=cell_id,
        ok=ok,
        stdout=stdout_buf.getvalue(),
        stderr=stderr_buf.getvalue(),
        result_repr=result_repr,
        images=cell_images,
        files=cell_files,
        running=jobs.running_count,
    )
