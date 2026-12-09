"""Environment probing: interpreters, virtualenvs, project manifests, PATH tools."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from ._shared import _require_dir

_DEFAULT_ENV_TOOLS = (
    "uv",
    "python3",
    "python",
    "pytest",
    "ruff",
    "ty",
    "node",
    "npm",
    "bun",
    "cargo",
    "go",
    "git",
    "rg",
)
_ENV_MANIFESTS = (
    "pyproject.toml",
    "uv.lock",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "Makefile",
    "justfile",
)


def env_info(*tools: str, cwd: str | Path = ".") -> str:
    """Inspect available runtimes, local venvs, project manifests, and PATH tools in one call."""
    base = _require_dir(str(cwd))
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    lines = [f"cwd: {base}", f"python: {py_ver} ({sys.executable})"]

    probe_tools = list(dict.fromkeys([*_DEFAULT_ENV_TOOLS, *tools]))
    found_tools: list[str] = []
    missing_extra: list[str] = []
    extra_set = set(tools)
    for name in probe_tools:
        resolved = shutil.which(name)
        if resolved:
            found_tools.append(f"{name}={resolved}")
        elif name in extra_set:
            missing_extra.append(f"{name}: not found")
    lines.append(f"tools: {', '.join(found_tools) if found_tools else 'none'}")
    if missing_extra:
        lines.extend(missing_extra)

    venv_parts: list[str] = []
    for rel in (".venv/bin", "venv/bin", "node_modules/.bin"):
        vdir = base / rel
        if vdir.is_dir():
            bins = sorted(p.name for p in vdir.iterdir() if p.is_file() or p.is_symlink())[:20]
            venv_parts.append(f"{rel} [{', '.join(bins)}]")
    lines.append(f"venvs: {'; '.join(venv_parts) if venv_parts else 'none'}")

    manifests = [name for name in _ENV_MANIFESTS if (base / name).is_file()]
    lines.append(f"manifests: {', '.join(manifests) if manifests else 'none'}")
    return "\n".join(lines)
