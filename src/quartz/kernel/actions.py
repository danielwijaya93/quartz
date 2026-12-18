"""Static action classifier for ipython tool calls.

Maps the calls in a cell onto the action categories the TUI reports
(`list_dir`, `find`, `read`, `edit`, `mcp`, `run`). Intent summarising lives in
`quartz.kernel.intent`.
"""

from __future__ import annotations

import ast
import logging
import re
import shlex
import warnings

logger = logging.getLogger(__name__)


logger = logging.getLogger(__name__)


_CATEGORY_ORDER = ("list_dir", "find", "read", "edit", "mcp", "run")


_LIST_PROGS = frozenset({"ls", "exa", "eza", "tree", "dir"})


_FIND_PROGS = frozenset({"rg", "grep", "ag", "ack", "find", "fd", "fdfind", "locate"})


_READ_PROGS = frozenset({"cat", "head", "tail", "less", "more", "bat", "nl", "wc", "awk"})


_EDIT_PROGS = frozenset({"touch", "mkdir", "rm", "rmdir", "mv", "cp", "chmod", "chown", "ln", "tee", "truncate"})


_EDIT_CALLS = frozenset(
    {
        "write_text",
        "write_bytes",
        "writelines",
        "mkdir",
        "makedirs",
        "unlink",
        "rmdir",
        "rename",
        "rmtree",
        "copy",
        "copy2",
        "copytree",
        "move",
    }
)


_SEARCH_VALUE_FLAGS = frozenset({"-e", "-m", "-A", "-B", "-C", "-g", "--glob", "--max-count"})


_BASH_CALL_RE = re.compile(r"\bbash\s*\(\s*([\"'])(.*?)\1", re.DOTALL)


_SH_FALLBACK_RE = re.compile(r"\b(?:sh|bash)\s*\(\s*([\"'])(.*?)\1", re.DOTALL)


_SEGMENT_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||;|\||\n)\s*")


_ENV_VAR_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _attr_chain(node: ast.AST) -> list[str]:
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    parts.reverse()
    return parts


def _parse_ast(code: str) -> ast.Module:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=SyntaxWarning)
        return ast.parse(code, "<ipython>", "exec")


def _strip_env_prefix(tokens: list[str], *, strict_ident: bool = True) -> list[str]:
    """Drop leading ``VAR=value`` assignments and ``sudo``/``env`` tokens."""
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in ("sudo", "env"):
            idx += 1
            continue
        if "=" in tok and not tok.startswith(("-", "=")):
            head = tok.split("=", 1)[0]
            if not strict_ident or (head and _ENV_VAR_RE.fullmatch(head)):
                idx += 1
                continue
        break
    return tokens[idx:]


def _tokenize_segment(seg: str, *, strict_ident: bool = True) -> tuple[str, list[str]] | None:
    seg = seg.strip()
    if not seg or seg.startswith("#"):
        return None
    try:
        tokens = shlex.split(seg)
    except ValueError:
        tokens = seg.split()
    tokens = _strip_env_prefix(tokens, strict_ident=strict_ident)
    if not tokens:
        return None
    return tokens[0].rsplit("/", 1)[-1], tokens[1:]


_PROG_CATEGORIES: tuple[tuple[frozenset[str], str], ...] = (
    (_LIST_PROGS, "list_dir"),
    (_FIND_PROGS, "find"),
    (_READ_PROGS, "read"),
    (_EDIT_PROGS, "edit"),
)


_QUIET_PROGS = frozenset({"echo", "printf"})


def _category_for_prog(prog: str, args: list[str]) -> str | None:
    """Category one shell program implies, or `None` when it implies nothing."""
    if prog == "sed":
        return "edit" if any(a.startswith("-i") for a in args) else "read"
    for progs, category in _PROG_CATEGORIES:
        if prog in progs:
            return category
    return None if prog in _QUIET_PROGS else "run"


def _classify_bash_command(cmd_str: str, found: set[str]) -> None:
    """Classify shell commands inside a bash(...) call."""
    cleaned = re.sub(r">+/dev/null|>+\s*/dev/null|\d*>&\d+", "", cmd_str)
    if re.search(r"(?:^|[^<])>{1,2}\s*\S+", cleaned):
        found.add("edit")

    for seg in _SEGMENT_SPLIT_RE.split(cmd_str):
        parsed = _tokenize_segment(seg, strict_ident=False)
        if parsed is None:
            continue
        prog, args = parsed
        category = _category_for_prog(prog, args)
        if category is not None:
            found.add(category)


def _intent_const(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _intent_const_int(node: ast.AST) -> int | None:
    return (
        node.value
        if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool)
        else None
    )


def _kw_str(node: ast.Call, name: str) -> str | None:
    return next((_intent_const(kw.value) for kw in node.keywords if kw.arg == name), None)


def _kw_int(node: ast.Call, name: str) -> int | None:
    return next((_intent_const_int(kw.value) for kw in node.keywords if kw.arg == name), None)


def _arg_str(node: ast.Call, pos: int, *kw_names: str) -> str | None:
    if len(node.args) > pos:
        val = _intent_const(node.args[pos])
        if val is not None:
            return val
    for name in kw_names:
        val = _kw_str(node, name)
        if val is not None:
            return val
    return None


def _arg_int(node: ast.Call, pos: int, kw_name: str) -> int | None:
    if len(node.args) > pos:
        val = _intent_const_int(node.args[pos])
        if val is not None:
            return val
    val = _kw_int(node, kw_name)
    if val is not None:
        return val
    raw = _kw_str(node, kw_name)
    return int(raw) if raw and raw.lstrip("-").isdigit() else None


_LIST_DIR_CALLS = frozenset({"listdir", "scandir", "iterdir", "walk"})


_FIND_CALLS = frozenset({"glob", "rglob", "iglob"})


_READ_CALLS = frozenset({"read_text", "read_bytes", "readlines", "readline"})


_SUBPROCESS_CALLS = frozenset({"run", "Popen", "check_output", "check_call", "call"})


_WRITE_MODE_CHARS = frozenset("wax+")


_CALL_NAME_CATEGORIES: tuple[tuple[frozenset[str], str], ...] = (
    (_LIST_DIR_CALLS, "list_dir"),
    (_FIND_CALLS, "find"),
    (_READ_CALLS, "read"),
)


_CHAIN_CATEGORIES: dict[tuple[str, ...], str] = {
    ("ls",): "list_dir",
    ("find",): "find",
    ("rg",): "find",
    ("read",): "read",
    ("edit",): "edit",
    ("write",): "edit",
    ("os", "system"): "run",
}


def _categories_for_bash_call(node: ast.Call) -> set[str]:
    """Categories for `bash("<command>")`; a non-literal command is a plain run."""
    cmd = _intent_const(node.args[0]) if node.args else None
    if cmd is None:
        return {"run"}
    found: set[str] = set()
    _classify_bash_command(cmd, found)
    return found


def _categories_for_call(node: ast.Call, chain: list[str]) -> set[str]:
    """Categories one call expression implies (`set()` when it implies none)."""
    root, name = chain[0], chain[-1]
    if root == "mcp" or name == "call_mcp_tool":
        return {"mcp"}
    if name == "bash":
        return _categories_for_bash_call(node)
    if name == "open":
        mode = _arg_str(node, 1, "mode") or "r"
        return {"edit" if any(ch in mode for ch in _WRITE_MODE_CHARS) else "read"}
    for names, category in _CALL_NAME_CATEGORIES:
        if name in names:
            return {category}
    if name in _EDIT_CALLS:
        return {"edit"}
    chain_category = _CHAIN_CATEGORIES.get(tuple(chain))
    if chain_category is not None:
        return {chain_category}
    if root == "subprocess" and len(chain) >= 2 and name in _SUBPROCESS_CALLS:
        return {"run"}
    return set()


def _categories_from_source(code: str) -> set[str]:
    """Fallback for cells that do not parse: `bash(...)` literals and `mcp.` mentions."""
    found: set[str] = set()
    for match in _BASH_CALL_RE.finditer(code):
        _classify_bash_command(match.group(2), found)
    if "mcp." in code:
        found.add("mcp")
    return found


def classify_cell_actions(code: str) -> list[str]:
    """Return ordered action category keys detected in an ipython cell."""
    try:
        tree = _parse_ast(code)
    except SyntaxError:
        found = _categories_from_source(code)
    else:
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                chain = _attr_chain(node.func)
                if chain:
                    found |= _categories_for_call(node, chain)
    return [cat for cat in _CATEGORY_ORDER if cat in found]


_PATH_HELPER_VERBS = {
    "edit": "Edit",
    "write": "Write",
    "view_image": "View",
    "view_media": "View",
    "attach_file": "Attach",
}
