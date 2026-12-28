"""Regression tests for per-cell overhead in the kernel compile path.

`_compile_cell` used to call `ast.fix_missing_locations(tree)`, which walks
every node of the parsed cell just to locate the two synthesized nodes in the
trailing-expression rewrite (~58% of `eval_cell` time on a 50-line cell under
cProfile). These tests pin the targeted-location replacement and the
no-copy membership semantics of `unresolved_global_names`.
"""

from __future__ import annotations

import ast
import symtable

import pytest

from quartz.kernel.exec_cell import _auto_import_for_ast, _compile_cell
from quartz.kernel.pycheck import unresolved_global_names


def test_compile_cell_does_not_walk_tree_for_locations(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("fix_missing_locations must not be called per cell")

    monkeypatch.setattr(ast, "fix_missing_locations", _boom)
    tree, compiled, has_trailing, key = _compile_cell("x = 1\nx + 1", "cell1")
    assert has_trailing
    assign = tree.body[-1]
    assert isinstance(assign, ast.Assign)
    assert assign.lineno == 2
    assert assign.targets[0].lineno == 2  # type: ignore[attr-defined]
    namespace: dict[str, object] = {}
    exec(compiled, namespace, namespace)
    assert namespace.pop(key) == 2


def test_compile_cell_without_trailing_expr_unchanged() -> None:
    _tree, compiled, has_trailing, _key = _compile_cell("x = 3", "cell1")
    assert not has_trailing
    namespace: dict[str, object] = {}
    exec(compiled, namespace, namespace)
    assert namespace["x"] == 3


class _ContainsOnly:
    """Container double without iteration: membership must be all the API needs."""

    def __init__(self, members: set[str]) -> None:
        self._members = members

    def __contains__(self, item: object) -> bool:
        return item in self._members

    def __iter__(self):  # type: ignore[no-untyped-def]
        raise AssertionError("allowed must not be iterated/copied")


def test_unresolved_global_names_membership_only() -> None:
    code = "def f():\n    return missing + helper\n"
    table = symtable.symtable(code, "<test>", "exec")
    assert unresolved_global_names(table, _ContainsOnly({"helper"})) == {"missing"}  # type: ignore[arg-type]
    # A plain dict works as the second allowed container (live namespace).
    assert unresolved_global_names(table, {"helper": object()}) == {"missing"}  # type: ignore[arg-type]
    assert unresolved_global_names(table, _ContainsOnly(set()), {"helper"}) == {"missing"}  # type: ignore[arg-type]


def test_unresolved_global_names_global_assignment_and_class_annotation() -> None:
    code = (
        "count = 0\ndef bump():\n    global count\n    count += 1\n    return count\nclass C:\n    x: int\n    y = x\n"
    )
    table = symtable.symtable(code, "<test>", "exec")
    assert unresolved_global_names(table, {"int"}) == set()


def test_auto_import_still_resolves_bare_stdlib_name() -> None:
    code = "os.getcwd()"
    tree = ast.parse(code, "<ipython>", "exec")
    namespace: dict[str, object] = {}
    _auto_import_for_ast(tree, code, namespace)
    assert "os" in namespace
