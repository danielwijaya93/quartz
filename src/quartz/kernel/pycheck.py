"""Static undefined-name checking for Python source, built on stdlib `symtable`."""

from __future__ import annotations

import ast
import builtins
import symtable
from collections.abc import Container, Iterator
from pathlib import Path

_STD_MODULE_DUNDERS: frozenset[str] = frozenset(
    {
        "__name__",
        "__file__",
        "__doc__",
        "__package__",
        "__spec__",
        "__all__",
        "__builtins__",
        "__annotations__",
        "__cached__",
        "__loader__",
        "__class__",
        "__qualname__",
        "__module__",
    }
)
BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins)) | _STD_MODULE_DUNDERS
MAX_WARNINGS = 10


def module_bound_names(table: symtable.SymbolTable) -> set[str]:
    """Names defined at module scope (assigned, imported, or def/class)."""
    return {
        s.get_name()
        for s in table.get_symbols()
        if s.is_assigned() or s.is_imported() or s.is_namespace() or s.is_parameter()
    }


def _walk_tables(table: symtable.SymbolTable) -> Iterator[symtable.SymbolTable]:
    yield table
    for child in table.get_children():
        yield from _walk_tables(child)


def unresolved_global_names(
    table: symtable.SymbolTable,
    allowed: Container[str],
    extra_allowed: Container[str] = (),
) -> set[str]:
    """Names that are read somewhere but never bound at module scope nor in `allowed`.

    `allowed`/`extra_allowed` are only ever membership-tested (never copied into a
    union set), so callers may pass a live namespace dict or a module-level
    frozenset at no per-call allocation cost. The symbol tables are walked once:
    referenced globals are collected during the walk and names bound via
    ``global X; X = ...`` inside a function are subtracted afterwards.
    """
    bound = module_bound_names(table)
    declared_global_bound: set[str] = set()
    candidates: set[str] = set()

    def _collect(scope: symtable.SymbolTable, class_bound: frozenset[str]) -> None:
        is_annotation = scope.get_type() == "annotation" or scope.get_name() == "__annotate__"
        for sym in scope.get_symbols():
            if sym.is_declared_global() and sym.is_assigned():
                declared_global_bound.add(sym.get_name())
            if sym.is_referenced() and sym.is_global():
                name = sym.get_name()
                if not (is_annotation and name in class_bound):
                    candidates.add(name)
        if scope.get_type() == "class":
            class_bound = class_bound | {
                s.get_name() for s in scope.get_symbols() if s.is_assigned() or s.is_imported() or s.is_namespace()
            }
        for child in scope.get_children():
            _collect(child, class_bound)

    _collect(table, frozenset())
    return {
        name
        for name in candidates
        if name not in bound and name not in declared_global_bound and name not in allowed and name not in extra_allowed
    }


def _first_load_lines(tree: ast.AST, names: set[str]) -> dict[str, int]:
    lines: dict[str, int] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Load)
            and node.id in names
            and (node.id not in lines or node.lineno < lines[node.id])
        ):
            lines[node.id] = node.lineno
    return lines


def _has_star_import(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names) for node in ast.walk(tree)
    )


def check_python_source(path: Path, content: str, *, allowed: frozenset[str] = frozenset()) -> list[str]:
    """Return up to 10 warnings (syntax errors / undefined names) for `.py` source.

    `allowed` names are treated as bound: the caller knows what it injects into the
    namespace being checked, and this module deliberately does not.
    """
    if path.suffix != ".py":
        return []
    try:
        tree = ast.parse(content, filename=str(path))
        table = symtable.symtable(content, str(path), "exec")
    except SyntaxError as exc:
        return [f"SyntaxError at line {exc.lineno}: {exc.msg}"]
    if _has_star_import(tree):
        return []
    missing = unresolved_global_names(table, BUILTIN_NAMES, allowed)
    lines = _first_load_lines(tree, missing)
    # Names without a source-level load are compiler-synthesized (e.g. __conditional_annotations__).
    ordered = sorted((lines[n], n) for n in missing if n in lines)
    return [f"line {lineno}: undefined name '{name}' (missing import?)" for lineno, name in ordered[:MAX_WARNINGS]]


AUTO_IMPORT_BLOCKLIST: frozenset[str] = frozenset(
    {
        "antigravity",
        "this",
        "test",
        "__hello__",
        "__phello__",
        "idlelib",
        "tkinter",
        "turtle",
        "turtledemo",
    }
)

LAZY_STDLIB_SYMBOLS: dict[str, tuple[str, str]] = {
    "Counter": ("collections", "Counter"),
    "defaultdict": ("collections", "defaultdict"),
    "deque": ("collections", "deque"),
    "OrderedDict": ("collections", "OrderedDict"),
    "namedtuple": ("collections", "namedtuple"),
    "dataclass": ("dataclasses", "dataclass"),
    "timedelta": ("datetime", "timedelta"),
    "timezone": ("datetime", "timezone"),
    "StringIO": ("io", "StringIO"),
    "BytesIO": ("io", "BytesIO"),
    "SimpleNamespace": ("types", "SimpleNamespace"),
    "ThreadPoolExecutor": ("concurrent.futures", "ThreadPoolExecutor"),
    "ProcessPoolExecutor": ("concurrent.futures", "ProcessPoolExecutor"),
    "partial": ("functools", "partial"),
    "lru_cache": ("functools", "lru_cache"),
    "Any": ("typing", "Any"),
}


def dotted_chains(tree: ast.AST) -> list[list[str]]:
    """Return ``[root, attr1, attr2, ...]`` for every Attribute chain rooted at a loaded Name."""
    chains: list[list[str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        parts: list[str] = []
        cur: ast.AST = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Load):
            chains.append([cur.id, *reversed(parts)])
    return chains
