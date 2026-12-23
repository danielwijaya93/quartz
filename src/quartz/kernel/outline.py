"""Structural file outline and symbol-targeted reading for the Quartz REPL."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

__all__ = ["outline"]

_MAX_OUTLINE_LINES = 200
_TS_EXTENSIONS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
_TS_DECL_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:export\s+(?:default\s+)?)?"
    r"(?:(?:declare|abstract)\s+)?"
    r"(?:(?P<kind>class|interface|type|enum)\s+(?P<tname>[A-Za-z_$][A-Za-z0-9_$]*)"
    r"|(?:async\s+)?(?P<fkind>function)\s+(?P<fname>[A-Za-z_$][A-Za-z0-9_$]*)"
    r"|(?:const|let|var)\s+(?P<cname>[A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>)"
)
_MD_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")


def _py_symbols(source: str) -> list[tuple[str, str, int, int, int]]:
    """Return `(qualname, display, start, end, depth)` for Python AST defs/classes."""
    tree = ast.parse(source)
    entries: list[tuple[str, str, int, int, int]] = []

    def _visit(body: list[ast.stmt], prefix: str, depth: int) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                end = node.end_lineno or node.lineno
                qname = f"{prefix}.{node.name}" if prefix else node.name
                entries.append((qname, f"class {node.name}", start, end, depth))
                _visit(node.body, qname, depth + 1)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                end = node.end_lineno or node.lineno
                qname = f"{prefix}.{node.name}" if prefix else node.name
                kw = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                args = [a.arg for a in node.args.args]
                sig = ", ".join(args[:5]) + (", ..." if len(args) > 5 else "")
                entries.append((qname, f"{kw} {node.name}({sig})", start, end, depth))

    _visit(tree.body, "", 0)
    return entries


_GO_DECL_RE = re.compile(
    r"^(?:func\s+(?:\((?P<recv>[^)]+)\)\s+)?(?P<fname>[A-Za-z_][A-Za-z0-9_]*)"
    r"|type\s+(?P<tname>[A-Za-z_][A-Za-z0-9_]*)(?:\[[^\]]+\])?\s+(?P<tkind>struct|interface)?)"
)
_RUST_DECL_RE = re.compile(
    r"^(?P<indent>[ \t]*)"
    r"(?:pub(?:\s*\([^)]*\))?\s+)?"
    r"(?:(?:async|unsafe|const)\s+)*"
    r"(?:(?P<kind>fn|struct|enum|trait|mod|type)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<impl>impl)(?:<[^>]*>)?\s+(?P<impl_target>[A-Za-z_][A-Za-z0-9_:<>,\s]*?)(?:\s*\{|\s+where\b))"
)
_JAVA_TYPE_RE = re.compile(
    r"^(?P<indent>[ \t]*)"
    r"(?:(?:public|protected|private|abstract|static|final|sealed|non-sealed)\s+)*"
    r"(?P<kind>@?interface|class|enum|record)\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)"
)
_JAVA_METHOD_RE = re.compile(
    r"^(?P<indent>[ \t]+)"
    r"(?:(?:public|protected|private|static|final|abstract|synchronized|default|native)\s+)+"
    r"(?:<[^>]+>\s+)?"
    r"(?:[A-Za-z_$][\w$.<>\[\]]*\s+)?"
    r"(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*\("
)
_JAVA_CONTROL_KW = frozenset({"if", "for", "while", "switch", "catch", "return", "new", "throw"})


def _scan_braces_in_line(line: str, state: dict[str, Any]) -> tuple[int, bool]:
    """Scan one line ignoring strings and // or /* */ comments; returns (delta, saw_open)."""
    delta = 0
    saw_open = False
    i = 0
    n = len(line)
    in_block = bool(state["block_comment"])
    quote: str | None = state["quote"]
    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""
        if in_block:
            if ch == "*" and nxt == "/":
                in_block = False
                i += 2
                continue
            i += 1
            continue
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "/" and nxt == "/":
            break
        if ch == "/" and nxt == "*":
            in_block = True
            i += 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch == "{":
            delta += 1
            saw_open = True
        elif ch == "}":
            delta -= 1
        i += 1
    state["block_comment"] = in_block
    if quote != "`":
        state["quote"] = None
    else:
        state["quote"] = quote
    return delta, saw_open


def _brace_block_end(lines: list[str], start_idx: int) -> int:
    """Estimate 1-based end line of a brace-delimited declaration."""
    depth = 0
    seen_brace = False
    state: dict[str, Any] = {"block_comment": False, "quote": None}
    for idx in range(start_idx, len(lines)):
        line = lines[idx]
        delta, saw_open = _scan_braces_in_line(line, state)
        if saw_open:
            seen_brace = True
        depth += delta
        if seen_brace and depth <= 0:
            return idx + 1
        if not seen_brace and line.rstrip().endswith(";"):
            return idx + 1
    return min(len(lines), start_idx + 1)


def _ts_symbols(source: str) -> list[tuple[str, str, int, int, int]]:
    lines = source.splitlines()
    entries: list[tuple[str, str, int, int, int]] = []
    for idx, line in enumerate(lines):
        m = _TS_DECL_RE.match(line)
        if not m:
            continue
        indent = len(m.group("indent").expandtabs(2))
        if indent > 2:
            continue
        name = m.group("tname") or m.group("fname") or m.group("cname")
        if not name:
            continue
        kind = m.group("kind") or m.group("fkind") or "const"
        start = idx + 1
        end = _brace_block_end(lines, idx)
        entries.append((name, f"{kind} {name}", start, end, 0))
    return entries


def _go_symbols(source: str) -> list[tuple[str, str, int, int, int]]:
    lines = source.splitlines()
    entries: list[tuple[str, str, int, int, int]] = []
    for idx, line in enumerate(lines):
        m = _GO_DECL_RE.match(line)
        if not m:
            continue
        start = idx + 1
        if m.group("fname"):
            name = m.group("fname")
            recv = m.group("recv")
            display = f"func ({recv.strip()}) {name}" if recv else f"func {name}"
            end = _brace_block_end(lines, idx)
        else:
            name = m.group("tname")
            tkind = m.group("tkind")
            display = f"type {name} {tkind}" if tkind else f"type {name}"
            end = _brace_block_end(lines, idx) if "{" in line else start
        entries.append((name, display, start, end, 0))
    return entries


def _rust_symbols(source: str) -> list[tuple[str, str, int, int, int]]:
    lines = source.splitlines()
    entries: list[tuple[str, str, int, int, int]] = []
    for idx, line in enumerate(lines):
        m = _RUST_DECL_RE.match(line)
        if not m:
            continue
        indent = len(m.group("indent").expandtabs(4))
        if indent > 4:
            continue
        depth = 1 if indent > 0 else 0
        if m.group("impl"):
            target = " ".join(m.group("impl_target").split())
            name = target
            display = f"impl {target}"
        else:
            kind = m.group("kind")
            name = m.group("name")
            display = f"{kind} {name}"
        start = idx + 1
        end = _brace_block_end(lines, idx)
        entries.append((name, display, start, end, depth))
    return entries


def _java_symbols(source: str) -> list[tuple[str, str, int, int, int]]:
    lines = source.splitlines()
    entries: list[tuple[str, str, int, int, int]] = []
    for idx, line in enumerate(lines):
        tm = _JAVA_TYPE_RE.match(line)
        if tm:
            indent = len(tm.group("indent").expandtabs(4))
            if indent <= 4:
                name = tm.group("name")
                kind = tm.group("kind")
                depth = 1 if indent > 0 else 0
                entries.append((name, f"{kind} {name}", idx + 1, _brace_block_end(lines, idx), depth))
            continue
        mm = _JAVA_METHOD_RE.match(line)
        if mm:
            indent = len(mm.group("indent").expandtabs(4))
            name = mm.group("name")
            if indent <= 8 and name not in _JAVA_CONTROL_KW:
                entries.append((name, f"method {name}()", idx + 1, _brace_block_end(lines, idx), 1))
    return entries


def _extract_symbols(path: Path, source: str) -> list[tuple[str, str, int, int, int]]:
    suffix = path.suffix.lower()
    if suffix == ".py":
        return _py_symbols(source)
    if suffix in _TS_EXTENSIONS:
        return _ts_symbols(source)
    if suffix == ".go":
        return _go_symbols(source)
    if suffix == ".rs":
        return _rust_symbols(source)
    if suffix == ".java":
        return _java_symbols(source)
    return []


def outline(path: str | Path) -> str:
    """Return a compact line-numbered structural map of classes/functions/headings in `path`."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"No such file: {path}")
    source = p.read_text(encoding="utf-8", errors="replace")
    total_lines = len(source.splitlines())
    suffix = p.suffix.lower()

    if suffix == ".md":
        out = [f"{path} ({total_lines} lines)"]
        fence_char: str | None = None
        fence_len = 0
        for idx, line in enumerate(source.splitlines(), 1):
            stripped = line.lstrip()
            if fence_char is not None:
                if stripped.startswith(fence_char * fence_len) and stripped[fence_len:].strip() == "":
                    fence_char = None
                    fence_len = 0
                continue
            if stripped.startswith(("```", "~~~")):
                ch = stripped[0]
                run = len(stripped) - len(stripped.lstrip(ch))
                if run >= 3:
                    fence_char = ch
                    fence_len = run
                    continue
            m = _MD_HEADING_RE.match(line)
            if m:
                out.append(f"L{idx}: {m.group(1)} {m.group(2)}")
                if len(out) >= _MAX_OUTLINE_LINES:
                    out.append("... [truncated]")
                    break
        return "\n".join(out)

    try:
        symbols = _extract_symbols(p, source)
    except SyntaxError as exc:
        return f"{path} ({total_lines} lines): SyntaxError while parsing outline: {exc}"

    if not symbols:
        return f"{path} ({total_lines} lines): (no symbols indexed; use read() or rg())"

    out = [f"{path} ({total_lines} lines)"]
    for _qname, display, start, end, depth in symbols[:_MAX_OUTLINE_LINES]:
        pad = "  " * depth
        out.append(f"L{start}-{end}: {pad}{display}")
    if len(symbols) > _MAX_OUTLINE_LINES:
        out.append(f"... [{len(symbols) - _MAX_OUTLINE_LINES} more symbols]")
    return "\n".join(out)
