"""Dynamic helper loading: built-in registry, user files, and prompt formatting."""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import inspect
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .env import env_info, now
from .fs import edit, find, ls, outline, read, write
from .media import attach_file, view_image, view_media
from .scratch import scratch
from .search import rg
from .skills import find_skills
from .todo import update_todo

# --- Registry and Extensibility ---

PROTECTED_NAMES: frozenset[str] = frozenset(
    {
        "bash",
        "spawn",
        "bash_jobs",
        "job_output",
        "wait_job",
        "kill_job",
        "list_sessions",
        "search_history",
        "read_session",
        "BashHandle",
        "BashResult",
        "cron",
        "cron_list",
        "cron_cancel",
        "mcp",
        "gather",
        "Path",
        "os",
        "sys",
        "json",
        "re",
        "asyncio",
        "time",
        "shutil",
        "__name__",
        "__builtins__",
        "_",
    }
)

BUILTIN_HELPERS: dict[str, Callable[..., Any]] = {
    "ls": ls,
    "find": find,
    "rg": rg,
    "outline": outline,
    "read": read,
    "edit": edit,
    "write": write,
    "view_image": view_image,
    "view_media": view_media,
    "attach_file": attach_file,
    "find_skills": find_skills,
    "env_info": env_info,
    "now": now,
    "scratch": scratch,
    "update_todo": update_todo,
}


def _check_python_source(path: Path, content: str) -> list[str]:
    """Run a fast stdlib-symtable check on `.py` source, returning up to 10 warnings."""
    from quartz.kernel.pycheck import check_python_source

    # The project helpers file is evaluated with the builtins injected, so bare
    # references to them are legal there and nowhere else.
    is_project_helpers = path.name == "helpers.py" and path.parent.name == ".quartz"
    allowed = (frozenset(BUILTIN_HELPERS) | PROTECTED_NAMES) if is_project_helpers else frozenset()
    return check_python_source(path, content, allowed=allowed)


@dataclasses.dataclass
class HelperInfo:
    name: str
    func: Callable[..., Any]
    source: str  # "builtin", "global", "project"
    signature: str
    doc: str
    file_path: str | None = None


@dataclasses.dataclass
class LoadedHelpers:
    functions: dict[str, Callable[..., Any]]
    infos: dict[str, HelperInfo]
    warnings: list[str] = dataclasses.field(default_factory=list)


def _extract_doc(func: Callable[..., Any]) -> str:
    import inspect

    doc = inspect.getdoc(func)
    if not doc:
        return "User-defined helper function."
    lines = doc.strip().splitlines()
    return lines[0].strip() if lines else "User-defined helper function."


def _extract_sig(func: Callable[..., Any]) -> str:
    import inspect

    try:
        return str(inspect.signature(func))
    except Exception:
        return "(...)"


def _load_helper_file(
    file_path: Path,
    source: str,
    target: LoadedHelpers,
) -> None:
    if not file_path.is_file():
        return
    path_hash = hashlib.sha256(str(file_path.resolve()).encode("utf-8")).hexdigest()[:10]
    mod_name = f"_quartz_helpers_{source}_{file_path.stem}_{path_hash}"
    mod = None
    try:
        spec = importlib.util.spec_from_file_location(mod_name, file_path)
        if spec is None or spec.loader is None:
            target.warnings.append(f"Could not load spec for helper file: {file_path}")
            return
        mod = importlib.util.module_from_spec(spec)
        # Pre-inject built-in helpers so custom helpers can call them directly
        for name, fn in BUILTIN_HELPERS.items():
            mod.__dict__.setdefault(name, fn)
        # Also pre-inject any already-registered custom functions from prior files
        for name, fn in target.functions.items():
            mod.__dict__.setdefault(name, fn)
        # Register before executing, mirroring the import system. Decorators that
        # resolve annotations through sys.modules (dataclass, NamedTuple, Enum)
        # otherwise fail with "'NoneType' object has no attribute '__dict__'".
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
    except Exception as exc:
        # Like importlib._bootstrap._load: never leave a half-executed module
        # registered, or a later load would find a broken entry.
        if mod is not None and sys.modules.get(mod_name) is mod:
            sys.modules.pop(mod_name, None)
        target.warnings.append(f"Failed to load helpers from {file_path}: {exc}")
        return

    exported_names = getattr(mod, "__all__", None)
    if exported_names is not None:
        candidates = [attr for attr in exported_names if hasattr(mod, attr)]
    else:
        import inspect

        candidates = [
            attr
            for attr in dir(mod)
            if not attr.startswith("_")
            and inspect.isfunction(getattr(mod, attr))
            and getattr(getattr(mod, attr), "__module__", None) == mod.__name__
        ]

    for attr_name in candidates:
        val = getattr(mod, attr_name)
        if not callable(val):
            continue
        if attr_name in PROTECTED_NAMES:
            target.warnings.append(f"Cannot override protected primitive '{attr_name}' in {file_path}")
            continue

        target.functions[attr_name] = val
        target.infos[attr_name] = HelperInfo(
            name=attr_name,
            func=val,
            source=source,
            signature=_extract_sig(val),
            doc=_extract_doc(val),
            file_path=str(file_path),
        )


def load_helpers(
    cwd: Path | None = None,
    *,
    global_helpers_path: Path | None = None,
    project_helpers_path: Path | None = None,
    include_builtin_metadata: bool = True,
) -> LoadedHelpers:
    """Load built-in helpers, then merge global ~/.quartz/helpers.py and project .quartz/helpers.py."""
    functions: dict[str, Callable[..., Any]] = {}
    infos: dict[str, HelperInfo] = {}
    loaded = LoadedHelpers(functions=functions, infos=infos, warnings=[])

    # 1. Register built-ins
    for name, fn in BUILTIN_HELPERS.items():
        functions[name] = fn
        if include_builtin_metadata:
            infos[name] = HelperInfo(
                name=name,
                func=fn,
                source="builtin",
                signature=_extract_sig(fn),
                doc=_extract_doc(fn),
                file_path=None,
            )

    # 2. Global helpers (~/.quartz/helpers.py)
    if global_helpers_path is not None:
        g_path = global_helpers_path
    else:
        env_g = os.getenv("QUARTZ_GLOBAL_HELPERS")
        g_path = Path(env_g).expanduser() if env_g else Path.home() / ".quartz" / "helpers.py"
    _load_helper_file(g_path, "global", loaded)

    # 3. Project-local helpers (.quartz/helpers.py)
    base_dir = (cwd or Path.cwd()).resolve()
    p_path = project_helpers_path if project_helpers_path is not None else base_dir / ".quartz" / "helpers.py"
    if p_path.is_file():
        _load_helper_file(p_path, "project", loaded)

    return loaded


def format_helpers_for_prompt(
    loaded: LoadedHelpers,
    *,
    headless: bool = False,
    channel: bool = False,
) -> str:
    """Assemble the ## REPL Functions markdown block for system prompt."""
    if headless:
        bash_sig = "`bash(command, cwd=None, timeout=120, env=None)`"
        bash_to_note = "Timeout 120s (raise for long builds/tests); stops foreground only"
        spawn_detach_default = "False"
        spawn_wait = (
            "Un-awaited `spawn()` jobs drain at cell end (up to 120s, then stay running for `await wait_job(pid)`); "
            "for >120s waits raise both timeouts. `detach=True` survives exit."
        )
    else:
        bash_sig = "`bash(command, cwd=None, timeout=30, env=None)`"
        bash_to_note = "Default 30s, max 120s (long -> `spawn()`); stops foreground only"
        spawn_detach_default = "True" if channel else "False"
        spawn_wait = f"Un-awaited `spawn()` jobs wake you (`[bash-done]`, never poll/sleep); `detach={spawn_detach_default}` default (`True` survives exit)."
    lines = [
        "## REPL Functions",
        "Explore first (read-only; before editing)",
        "- `ls(path='.', cwd=None)`: list one directory.",
        "- `find(pattern='*', path='.', limit=200, cwd=None)`: glob files by name/extension.",
        "- `rg(pattern, path='.', glob=None, max_hits=100, fixed=False, context=0, cwd=None)`: search contents; "
        "`fixed=True` literal, `context=3` only if needed; keep hits lean.",
        "- `outline(path)`: class/function map for large files.",
        "- `read(*paths, start=1, end=200, raw=False)`: exact lines; `end=0` = EOF. Internal 16,000-char cap (not a parameter) — follow the continuation hint. `raw=True` only before `edit()`.",
        "Edit and write",
        "- `edit(path, edits=[(old, new), ...])`: unique, non-overlapping, atomic; batch per file, short matches. Read first; returns unified diff.",
        "- `write(path, content)`: new/whole file only; small patch → `edit()`. Confirms chars written.",
        "Run, wait, schedule",
        f"- {bash_sig}: **blocking** shell (`str`/argv, fresh shell, prefer over `subprocess.run`); returns `BashResult(.exit_code/.output/.duration/.timed_out/.pid)` (no `await`), e.g. `print(bash('git status').output)`. "
        f"{bash_to_note} (`nohup CMD >/tmp/name.log 2>&1 &` survives). >24k chars: 1/3 head + 2/3 tail + file.",
        f"- `spawn(command, cwd=None, timeout=600, env=None, detach={spawn_detach_default})`: background job (builds, full tests, installs, deploys); `.pid/.running/.tail(n)/.output()/.kill()`; "
        "`bash_jobs()`, `job_output(pid)`, `await wait_job(pid, timeout=None)`, `kill_job(pid, sig=15, grace=5.0)`. "
        f"{spawn_wait} Workers via `spawn('... quartz -p ...')`, never `Popen`.",
        "- `gather(*coros)`: independent async calls only.",
    ]
    if not headless:
        lines.append(
            "- `cron(schedule, prompt, max_runs=None, once=False)`, `cron_list()`, `cron_cancel(job_id)`: `[cron]` wakes; "
            "the scheduled prompt says what to report (progress, or change-only ending `NO_REPLY`)."
        )
    lines.extend(
        [
            "- `env_info(*tools, cwd='.')`: probe Python/venvs/PATH before installing.",
            "See and deliver",
            "- `view_image(path)` / `view_media(path)`: inspect generated media before claiming it's right.",
            "- `attach_file(path, label=None)`: deliver file in reply; call in-cell before final text. Files only.",
            "Skills, history, state",
            "- `find_skills(query='', skills_dir=None, limit=0, cwd=None)`: `limit=0` returns all matches — set query/limit; `read()` only the chosen SKILL.md.",
            "- Session history: `list_sessions(limit=20, offset=0, cwd=None)`, `search_history(query, limit=10)`, `read_session(session_id, limit=40, offset=0)`.",
            "- `update_todo(todos)`: checklist at 3+ steps (`pending|in_progress|completed`, or `[]`).",
            "- `scratch()`: temp files. `now(tz=None)`: time-sensitive answers.",
            "- Cells: `os/sys/json/re/asyncio/time/shutil/Path` pre-injected; stdlib (`pathlib`/`glob`/`datetime`/`urllib`/`subprocess`) + `httpx2`/`yaml` auto-import — never import in cells (`.py` files DO import explicitly). "
            "HTTP: `httpx2` instead of urllib (`httpx2.get(url, timeout=30).json()`).",
        ]
    )
    custom_helpers = [info for info in loaded.infos.values() if info.source in ("global", "project")]
    if custom_helpers:
        lines.append(
            "- Custom helpers: prefer a listed helper matching the task over reimplementing the same wrapper in every cell:"
        )
        for ch in sorted(custom_helpers, key=lambda x: (x.source != "project", x.name)):
            prefix = "async " if inspect.iscoroutinefunction(ch.func) else ""
            lines.append(f"  - `{prefix}{ch.name}{ch.signature}`: {ch.doc} ({ch.source})")
    return "\n".join(lines)
