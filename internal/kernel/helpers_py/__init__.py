"""Pluggable REPL helper functions with built-in defaults and user-level extensibility.

Implementation is split by domain (`fs`, `search`, `media`, `skills`, `env`,
`loader`); this module is the public surface, so `from quartz.kernel.helpers
import read` keeps working no matter which submodule owns it.
"""

from __future__ import annotations

import shutil
from typing import Any

from ._shared import (
    _EXTRA_MIME_TYPES,
    _FILES_VAR,
    _IGNORE_DIRS,
    _IMAGES_VAR,
    _closest_path_hint,
    _format_file_size,
    _guess_mime_type,
    _record_cell_file,
    _record_cell_image,
    _require_dir,
    _resolve_with_cwd,
    _truncate,
)
from .env import _DEFAULT_ENV_TOOLS, _ENV_MANIFESTS, env_info, now
from .fs import (
    MAX_EDIT_DIFF_CHARS,
    MAX_READ_CHARS,
    _atomic_write,
    _check_python_source,
    _closest_match_hint,
    _find_unique_rstrip_span,
    _match_line_numbers,
    _read_single,
    edit,
    find,
    ls,
    outline,
    read,
    write,
)
from .loader import (
    BUILTIN_HELPERS,
    PROTECTED_NAMES,
    HelperInfo,
    LoadedHelpers,
    _extract_doc,
    _extract_sig,
    _load_helper_file,
    format_helpers_for_prompt,
    load_helpers,
)
from .media import attach_file, view_image, view_media
from .scratch import scratch
from .search import _RG_DEFAULT_EXCLUDES, _RG_MAX_COLUMNS, _RG_TIMEOUT, _rg_external, _rg_python, rg
from .skills import (
    _parse_skill_frontmatter,
    discover_skills,
    expand_skill_prompt,
    find_skills,
    resolve_skill_command,
    skill_slash_commands,
    strip_skill_injection,
)
from .todo import _set_todo_rpc, update_todo

__all__ = [
    "BUILTIN_HELPERS",
    "MAX_EDIT_DIFF_CHARS",
    "MAX_READ_CHARS",
    "PROTECTED_NAMES",
    "HelperInfo",
    "LoadedHelpers",
    "attach_file",
    "discover_skills",
    "edit",
    "env_info",
    "expand_skill_prompt",
    "find",
    "find_skills",
    "format_helpers_for_prompt",
    "load_helpers",
    "ls",
    "now",
    "outline",
    "read",
    "resolve_skill_command",
    "rg",
    "scratch",
    "skill_slash_commands",
    "strip_skill_injection",
    "update_todo",
    "view_image",
    "view_media",
    "write",
]


def __getattr__(name: str) -> Any:
    """Resolve `subprocess` lazily (tests monkeypatch `quartz.kernel.helpers.subprocess`)."""
    if name == "subprocess":
        import subprocess

        globals()["subprocess"] = subprocess
        return subprocess
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
