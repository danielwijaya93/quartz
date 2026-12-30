"""Filesystem helpers: listing, finding, reading, writing, editing, outlines."""

from __future__ import annotations

import difflib
import itertools
import os
import stat
from pathlib import Path

from ._shared import (
    _IGNORE_DIRS,
    _closest_path_hint,
    _require_dir,
    _resolve_with_cwd,
    _truncate,
)


def _check_python_source(path: Path, content: str) -> list[str]:
    """Late-bound: use quartz.kernel.pycheck if available, else fall back to stdlib ast.parse."""
    try:
        from .loader import _check_python_source as check

        return check(path, content)
    except ImportError:
        import ast

        try:
            ast.parse(content, filename=str(path))
            return []
        except SyntaxError as exc:
            lineno = exc.lineno or 0
            return [f"SyntaxError at line {lineno}: {exc.msg}"]


MAX_READ_CHARS = 16_000
MAX_EDIT_DIFF_CHARS = 1_500


def ls(path: str = ".", *, cwd: str | Path | None = None) -> list[str]:
    """List sorted entries in a directory (trailing `/` for directories)."""
    target = _resolve_with_cwd(path, cwd)
    p = _require_dir(target)
    try:
        items = list(p.iterdir())
    except PermissionError as exc:
        raise PermissionError(f"Permission denied: {path}") from exc
    items.sort(key=lambda x: (not x.is_dir(), x.name.lower()))
    return [f"{item.name}/" if item.is_dir() else item.name for item in items]


def find(pattern: str = "*", path: str = ".", limit: int = 200, *, cwd: str | Path | None = None) -> list[str]:
    """Find files matching a glob pattern, skipping .git/.venv/node_modules.

    Symlinked directories are not followed; unreadable directories are skipped.
    """
    root = _require_dir(_resolve_with_cwd(path, cwd)).resolve()
    hits: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORE_DIRS)
        rel_dir = Path(dirpath).relative_to(root)
        for fname in sorted(filenames):
            rel = str(rel_dir / fname) if str(rel_dir) != "." else fname
            import fnmatch

            if fnmatch.fnmatch(fname, pattern) or fnmatch.fnmatch(rel, pattern):
                hits.append(rel)
                if len(hits) >= limit:
                    return hits
    return hits


def _read_single(
    path: str | Path,
    start: int,
    end: int | None,
    raw: bool,
    char_budget: int,
) -> tuple[str, int, int, int, int | None]:
    """Read one file's line range; returns (body, first, last, total_lines, truncated_at)."""
    p = Path(path).expanduser()
    s = max(1, start)
    out: list[str] = []
    total_lines = 0
    last_read = s - 1
    char_count = 0
    truncated_at: int | None = None
    with p.open("r", encoding="utf-8", errors="replace") as fh:
        for idx, raw_line in enumerate(fh, 1):
            total_lines = idx
            if idx < s:
                continue
            if end is not None and idx > end:
                continue
            clean = raw_line.rstrip("\n").rstrip("\r")
            formatted = clean if raw else f"{idx}: {clean}"
            if not out and len(formatted) > char_budget:
                out.append(f"{formatted[:char_budget]}... [line truncated]")
                last_read = idx
                truncated_at = idx + 1
                break
            if out and char_count + len(formatted) + 1 > char_budget:
                truncated_at = idx
                break
            out.append(formatted)
            char_count += len(formatted) + 1
            last_read = idx
    return "\n".join(out), s, last_read, total_lines, truncated_at


def read(*paths: str | Path | int | None, start: int = 1, end: int | None = 200, raw: bool = False) -> str:
    """Read 1-based inclusive line ranges from one or more files (raw=True omits line numbers for edit())."""
    if not paths:
        raise ValueError("read() requires at least one path")

    # Support legacy positional read(path, start, end) alongside read(p1, p2, ...).
    file_paths: tuple[str | Path | int | None, ...] = paths
    if len(paths) == 2 and isinstance(paths[1], int):
        start = paths[1]
        file_paths = (paths[0],)
    elif len(paths) == 3 and isinstance(paths[1], int) and (paths[2] is None or isinstance(paths[2], int)):
        start = paths[1]
        end = paths[2]
        file_paths = (paths[0],)

    stop_end = None if end == 0 else end
    if len(file_paths) == 1:
        path = file_paths[0]
        if not isinstance(path, (str, Path)):
            raise TypeError(f"Expected str or Path, got {type(path).__name__}")
        p = Path(path).expanduser()
        if not p.exists():
            raise FileNotFoundError(f"No such file: {path}{_closest_path_hint(p)}")
        body, s, last_read, total_lines, truncated_at = _read_single(p, start, stop_end, raw, MAX_READ_CHARS)
        if s > total_lines:
            return f"(EOF: file has {total_lines} lines)"
        path_str = str(path)
        if truncated_at is not None:
            raw_arg = ", raw=True" if raw else ""
            return (
                f"{body}\n... [truncated at {MAX_READ_CHARS:,} chars; "
                f"continue with read({path_str!r}, start={truncated_at}, end={end}{raw_arg})]"
            )
        remaining = total_lines - last_read
        if remaining > 0:
            raw_arg = ", raw=True" if raw else ""
            return (
                f"{body}\n\n--- [{remaining} more lines; "
                f"continue with read({path_str!r}, start={last_read + 1}{raw_arg})] ---"
            )
        return body

    blocks: list[str] = []
    remaining_budget = MAX_READ_CHARS
    for path in file_paths:
        if not isinstance(path, (str, Path)):
            raise TypeError(f"Expected str or Path, got {type(path).__name__}")
        path_str = str(path)
        p = Path(path).expanduser()
        if not p.is_file():
            blocks.append(f"=== {path_str} ===\n[missing: no such file{_closest_path_hint(p)}]")
            continue
        if remaining_budget <= 0:
            blocks.append(f"=== {path_str} ===\n... [skipped: {MAX_READ_CHARS:,} char budget reached]")
            continue
        body, s, last_read, total_lines, truncated_at = _read_single(p, start, stop_end, raw, remaining_budget)
        remaining_budget -= len(body)
        if s > total_lines:
            blocks.append(f"=== {path_str} ===\n(EOF: file has {total_lines} lines)")
            continue
        stopped_early = truncated_at is not None or (stop_end is not None and total_lines > stop_end)
        if stopped_early:
            header = f"=== {path_str} ({s}-{last_read}; more lines follow) ==="
        else:
            header = f"=== {path_str} ({s}-{last_read} of {total_lines} lines) ==="
        remaining = total_lines - last_read
        if truncated_at is not None:
            body += f"\n--- [truncated at char cap; continue with read({path_str!r}, start={truncated_at})] ---"
        elif stop_end is not None and total_lines > stop_end:
            body += f"\n--- [more lines; continue with read({path_str!r}, start={last_read + 1})] ---"
        elif remaining > 0:
            body += f"\n--- [{remaining} more lines] ---"
        blocks.append(f"{header}\n{body}")
    return "\n\n".join(blocks)


def _atomic_write(path: Path, content: str, newline: str | None = None) -> None:
    """Atomically write content to path using a temp file in the same directory.

    New files get the process umask applied by the kernel at `open(2)` time (no global
    `os.umask` mutation); existing files keep their current permission bits.
    """
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else None
    tmp_path = target.parent / f".{target.name}.{os.urandom(16).hex()}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as tmp:
            tmp.write(content)
            tmp.flush()
            if existing_mode is not None:
                os.fchmod(tmp.fileno(), existing_mode)
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _find_unique_rstrip_span(text: str, old: str) -> tuple[int, int] | None:
    """Return (start, end) offsets in `text` matching `old` after rstrip() per line, if unique."""
    if not old:
        return None
    old_lines = [line.rstrip() for line in old.splitlines()]
    if not old_lines:
        return None
    raw_lines = text.splitlines(keepends=True)
    stripped_lines = [line.rstrip("\r\n").rstrip() for line in raw_lines]
    n = len(old_lines)
    matches: list[int] = [
        i
        for i in range(len(stripped_lines) - n + 1)
        if stripped_lines[i] == old_lines[0] and stripped_lines[i : i + n] == old_lines
    ]
    if len(matches) != 1:
        return None
    start_idx = matches[0]
    start = sum(len(line) for line in raw_lines[:start_idx])
    span = "".join(raw_lines[start_idx : start_idx + n])
    # Preserve whether `old` ended with a newline so surrounding line breaks stay intact.
    if not old.endswith(("\n", "\r")):
        if span.endswith("\r\n"):
            span = span[:-2]
        elif span.endswith(("\n", "\r")):
            span = span[:-1]
    return start, start + len(span)


def _match_line_numbers(text: str, old: str, limit: int = 8) -> list[int]:
    """Return 1-based line numbers where `old` begins in `text`."""
    if not old:
        return []
    lines: list[int] = []
    pos = 0
    while len(lines) < limit:
        idx = text.find(old, pos)
        if idx == -1:
            break
        lines.append(text.count("\n", 0, idx) + 1)
        pos = idx + len(old)
    return lines


def _closest_match_hint(text: str, old: str) -> str:
    """Return a concise closest-match snippet with line number for failed `edit()` calls."""
    text_lines = text.splitlines()
    old_lines = old.splitlines()
    if not text_lines or not old_lines:
        return ""
    window = min(len(old_lines), len(text_lines))
    best_ratio = 0.0
    best_idx = 0
    old_joined = "\n".join(old_lines)
    # Cap scan on huge files to keep failure diagnostics instantaneous.
    max_start = min(len(text_lines) - window + 1, 2000)
    matcher = difflib.SequenceMatcher(None, old_joined, "")
    for i in range(max_start):
        cand = "\n".join(text_lines[i : i + window])
        matcher.set_seq2(cand)
        ratio = matcher.quick_ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_idx = i
    if best_ratio < 0.45:
        return ""
    snippet = "\n".join(f"{best_idx + j + 1}: {text_lines[best_idx + j]}" for j in range(min(window, 6)))
    return f". Closest match around line {best_idx + 1}:\n{snippet}"


def edit(path: str, edits: list[tuple[str, str]]) -> str:
    """Make precise file edits: one or more targeted replacements in a single call.

    Each old text must uniquely match the original file (matched against the
    original, not incrementally) and edits must not overlap. Batch changes to
    one file in a single call; keep matches short and non-overlapping; merge
    nearby changes into one edit instead of spanning large unchanged regions.
    Read the target section first (read with raw=True for exact text) — blind
    edits fail on mismatch. All edits apply atomically or not at all.
    """
    if isinstance(edits, tuple) and len(edits) == 2 and all(isinstance(e, str) for e in edits):
        raise TypeError("edit() requires edits as a list of (old, new) pairs, e.g. edit(path, [(old, new)])")
    if not isinstance(edits, (list, tuple)):
        raise TypeError("edit() requires edits as a list of (old, new) pairs, e.g. edit(path, [(old, new)])")
    if not edits:
        raise ValueError("edit() requires at least one (old, new) pair in edits")
    pairs: list[tuple[str, str]] = []
    for i, item in enumerate(edits):
        if isinstance(item, dict) and "old" in item and "new" in item:
            old_i, new_i = item["old"], item["new"]
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            old_i, new_i = item
        else:
            raise TypeError(f"edits[{i}] must be an (old, new) pair, got {item!r}")
        if not isinstance(old_i, str) or not isinstance(new_i, str):
            raise TypeError(f"edits[{i}] old and new must both be str")
        if not old_i:
            raise ValueError(f"edits[{i}] old text must be non-empty")
        pairs.append((old_i, new_i))

    p = Path(path).expanduser()
    raw_bytes = p.read_bytes()
    has_crlf = b"\r\n" in raw_bytes
    text = raw_bytes.decode("utf-8")

    spans: list[tuple[int, int, str]] = []
    for idx, (old, new) in enumerate(pairs):
        # Adapt line endings to the file's convention.
        if old not in text:
            if has_crlf and "\r\n" not in old and "\n" in old:
                adapted_old = old.replace("\n", "\r\n")
                if adapted_old in text:
                    old = adapted_old
            elif not has_crlf and "\r\n" in old:
                adapted_old = old.replace("\r\n", "\n")
                if adapted_old in text:
                    old = adapted_old
        if has_crlf and "\r\n" not in new and "\n" in new:
            new = new.replace("\n", "\r\n")

        count = text.count(old)
        if count == 1:
            start = text.find(old)
            spans.append((start, start + len(old), new))
        elif count > 1:
            lines = _match_line_numbers(text, old)
            line_info = f" (lines {', '.join(map(str, lines))})" if lines else ""
            raise ValueError(
                f"Edit {idx + 1}: target text matched {count} times in {path}{line_info}; provide more context"
            )
        else:
            # Fallback: match ignoring trailing whitespace per line only when unique.
            matched = _find_unique_rstrip_span(text, old)
            if matched is None:
                hint = _closest_match_hint(text, old)
                raise ValueError(f"Edit {idx + 1}: target text not found in {path}{hint}")
            spans.append((matched[0], matched[1], new))

    spans.sort(key=lambda s: s[0])
    for prev, cur in itertools.pairwise(spans):
        if cur[0] < prev[1]:
            raise ValueError(
                "Edits overlap in the same file region; merge nearby changes into one edit instead of emitting overlapping edits"
            )

    parts: list[str] = []
    pos = 0
    for start, end, new in spans:
        parts.append(text[pos:start])
        parts.append(new)
        pos = end
    parts.append(text[pos:])
    updated = "".join(parts)
    _atomic_write(p, updated, newline="")

    diff_lines = list(
        difflib.unified_diff(
            text.splitlines(),
            updated.splitlines(),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=2,
            lineterm="",
        )
    )
    if not diff_lines:
        msg = f"Updated {path} (no changes)"
    else:
        msg = f"Updated {path}\n{_truncate(chr(10).join(diff_lines), MAX_EDIT_DIFF_CHARS)}"
    if p.suffix == ".py":
        warnings = _check_python_source(p, updated)
        if warnings:
            msg += "\n[python check]\n" + "\n".join(warnings)
    return msg


def write(path: str, content: str) -> str:
    """Write `content` to `path`, creating parent directories as needed."""
    p = Path(path).expanduser()
    _atomic_write(p, content)
    msg = f"Wrote {len(content)} chars to {path}"
    if p.suffix == ".py":
        warnings = _check_python_source(p, content)
        if warnings:
            msg += "\n[python check]\n" + "\n".join(warnings)
    return msg


def outline(path: str) -> str:
    """Return a compact class/function line-range map for navigating a source file."""
    try:
        from quartz.kernel.outline import outline as _outline

        return _outline(path)
    except ImportError:
        p = Path(path).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"No such file: {path}")
        if p.suffix == ".py":
            import ast

            src = p.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src, filename=str(p))
            lines: list[str] = []
            for node in tree.body:
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    end = getattr(node, "end_lineno", node.lineno)
                    kind = "class" if isinstance(node, ast.ClassDef) else "def"
                    lines.append(f"{kind} {node.name} ({node.lineno}-{end})")
            return "\n".join(lines) if lines else "(no top-level definitions)"
        return f"outline() requires optional quartz.kernel.outline module for {p.suffix or 'this'} files"
