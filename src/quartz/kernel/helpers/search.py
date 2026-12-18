"""Ripgrep-backed search helpers (external `rg` when present, Python walk otherwise)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from ._shared import _IGNORE_DIRS, _closest_path_hint, _resolve_with_cwd
from .fs import find

_RG_DEFAULT_EXCLUDES = (
    "!**/dist/**",
    "!**/build/**",
    "!**/.tooling/**",
    "!**/.next/**",
    "!**/coverage/**",
    "!**/node_modules/**",
    "!**/.venv/**",
    "!**/__pycache__/**",
    "!*.min.js",
    "!*.min.css",
)
_RG_MAX_COLUMNS = 200

_RG_TIMEOUT = 15


def _rg_external(pattern: str, path: str, glob: str | None, max_hits: int, fixed: bool, context: int) -> str:
    cmd = [
        "rg",
        "-n",
        "--no-heading",
        "--color=never",
        "--max-columns",
        str(_RG_MAX_COLUMNS),
        "--max-columns-preview",
        "-m",
        str(max_hits),
    ]
    if fixed:
        cmd.append("-F")
    if context > 0:
        cmd.extend(["-C", str(context)])
    # Exclude noisy build/vendor artifacts unless the caller explicitly targets one of them.
    path_parts = set(Path(path).parts)
    if not (path_parts & _IGNORE_DIRS):
        for excl in _RG_DEFAULT_EXCLUDES:
            cmd.extend(["-g", excl])
    if glob:
        cmd.extend(["-g", glob])
    cmd.extend(["--", pattern, path])

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_RG_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"rg timed out after {_RG_TIMEOUT}s; narrow the pattern or path"
    if proc.returncode == 0:
        line_cap = max_hits * (2 * context + 2) if context > 0 else max_hits
        return "\n".join(proc.stdout.strip().splitlines()[:line_cap])
    if proc.returncode == 1:
        return "(no matches)"
    return proc.stderr.strip() or f"rg exited with code {proc.returncode}"


def _rg_python(pattern: str, path: str, glob: str | None, max_hits: int, fixed: bool, context: int) -> str:
    try:
        regex = re.compile(re.escape(pattern) if fixed else pattern)
    except re.error as exc:
        return f"Invalid regex {pattern!r}: {exc}"
    root = Path(path).expanduser()
    files = [root] if root.is_file() else [root / rel for rel in find(glob or "*", str(root), limit=2000)]
    hits: list[str] = []
    match_count = 0
    for fpath in files:
        try:
            file_lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        emitted: set[int] = set()
        for idx, line in enumerate(file_lines, 1):
            if regex.search(line):
                match_count += 1
                lo = max(1, idx - context)
                hi = min(len(file_lines), idx + context)
                for cur in range(lo, hi + 1):
                    if cur in emitted:
                        continue
                    emitted.add(cur)
                    cur_line = file_lines[cur - 1]
                    clipped = (
                        cur_line if len(cur_line) <= _RG_MAX_COLUMNS else f"{cur_line[:_RG_MAX_COLUMNS]}... [truncated]"
                    )
                    sep = ":" if cur == idx else "-"
                    hits.append(f"{fpath}:{cur}{sep}{clipped}")
                if match_count >= max_hits:
                    return "\n".join(hits)
    return "\n".join(hits) if hits else "(no matches)"


def rg(
    pattern: str,
    path: str = ".",
    glob: str | None = None,
    max_hits: int = 100,
    fixed: bool = False,
    context: int = 0,
    *,
    cwd: str | Path | None = None,
) -> str:
    """Search files for a regex pattern (or literal string if fixed=True) and return `file:line:text` matches."""
    ctx = max(0, int(context))
    expanded_path = str(Path(_resolve_with_cwd(path, cwd)).expanduser())
    if not Path(expanded_path).exists():
        return f"Path not found: {path}{_closest_path_hint(Path(expanded_path))}"
    if shutil.which("rg"):
        return _rg_external(pattern, expanded_path, glob, max_hits, fixed, ctx)
    return _rg_python(pattern, expanded_path, glob, max_hits, fixed, ctx)
