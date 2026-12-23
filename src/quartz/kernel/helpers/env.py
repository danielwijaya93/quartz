"""Environment probing: interpreters, virtualenvs, project manifests, PATH tools."""

from __future__ import annotations

import datetime
import os
import shutil
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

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


_CONDA_ENV_ROOTS: tuple[Path, ...] = (
    Path("/opt/miniconda3/envs"),
    Path("/opt/conda/envs"),
)


def _same_python_env(candidate: Path) -> bool:
    exe = Path(sys.executable).resolve()
    cand = candidate.resolve()
    return cand == exe or cand.parent == exe.parent


def _discover_conda_envs(roots: tuple[Path, ...] | None = None) -> list[tuple[str, Path]]:
    """Return ``(env_name, python_path)`` for container Conda envs, preferring ``testbed``."""
    found: list[tuple[str, Path]] = []
    seen_dirs: set[Path] = set()
    for root in _CONDA_ENV_ROOTS if roots is None else roots:
        if not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir(), key=lambda p: (p.name != "testbed", p.name))
        except OSError:
            continue
        for env_dir in entries:
            if not env_dir.is_dir():
                continue
            py = env_dir / "bin" / "python"
            py_dir = py.parent.resolve()
            if py.exists() and not _same_python_env(py) and py_dir not in seen_dirs:
                seen_dirs.add(py_dir)
                found.append((env_dir.name, py))
    found.sort(key=lambda item: item[0] != "testbed")
    return found


def detect_external_python_envs(base_cwd: Path, *, skip_dirs: set[Path] | None = None) -> list[tuple[str, Path]]:
    """Detect ``VIRTUAL_ENV``, ``CONDA_PREFIX``, and container Conda Python envs != ``sys.executable``."""
    envs: list[tuple[str, Path]] = []
    seen_dirs: set[Path] = {d.resolve() for d in (skip_dirs or ())}

    virtual_env = os.environ.get("VIRTUAL_ENV", "").strip()
    if virtual_env:
        py = Path(virtual_env) / "bin" / "python"
        py_dir = py.parent.resolve()
        if py.exists() and not _same_python_env(py) and py_dir not in seen_dirs:
            seen_dirs.add(py_dir)
            envs.append(("VIRTUAL_ENV", py))

    conda_prefix = os.environ.get("CONDA_PREFIX", "").strip()
    if conda_prefix:
        py = Path(conda_prefix) / "bin" / "python"
        py_dir = py.parent.resolve()
        if py.exists() and not _same_python_env(py) and py_dir not in seen_dirs:
            seen_dirs.add(py_dir)
            envs.append(("CONDA_PREFIX", py))

    has_local_venv = (base_cwd / ".venv").is_dir() or (base_cwd / "venv").is_dir()
    if not has_local_venv and not conda_prefix:
        for name, py in _discover_conda_envs():
            py_dir = py.parent.resolve()
            if py_dir not in seen_dirs:
                seen_dirs.add(py_dir)
                envs.append((f"conda:{name}", py))

    return envs


def format_python_env_hint(base_cwd: Path) -> str | None:
    """Return a concise interpreter hint when a project/container Python differs from ``sys.executable``."""
    for rel, label in ((".venv/bin/python", ".venv"), ("venv/bin/python", "venv")):
        venv_py = base_cwd / rel
        if venv_py.exists() and not _same_python_env(venv_py):
            suffix = " or uv run" if label == ".venv" else ""
            return (
                f"[hint] Project {label} detected at {rel}; run project scripts/tests via bash('{rel} ...'){suffix}.\n"
            )
    envs = detect_external_python_envs(base_cwd)
    if envs:
        label, py = envs[0]
        return f"[hint] {label} Python detected at {py}; run project scripts/tests via bash('{py} ...').\n"
    return None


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
    local_bin_dirs: set[Path] = set()
    for rel in (".venv/bin", "venv/bin", "node_modules/.bin"):
        vdir = base / rel
        if vdir.is_dir():
            local_bin_dirs.add(vdir.resolve())
            bins = sorted(p.name for p in vdir.iterdir() if p.is_file() or p.is_symlink())[:20]
            venv_parts.append(f"{rel} [{', '.join(bins)}]")
    for label, py in detect_external_python_envs(base, skip_dirs=local_bin_dirs):
        venv_parts.append(f"{label}={py}")
    lines.append(f"venvs: {'; '.join(venv_parts) if venv_parts else 'none'}")

    manifests = [name for name in _ENV_MANIFESTS if (base / name).is_file()]
    lines.append(f"manifests: {', '.join(manifests) if manifests else 'none'}")
    return "\n".join(lines)


def now(tz: str | None = None) -> str:
    """Return current time in ``tz`` (default: local timezone) plus UTC."""
    current_utc = datetime.datetime.now(datetime.UTC)
    utc_str = current_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
    if tz is not None:
        if tz.upper() == "UTC":
            return current_utc.strftime("%Y-%m-%d %H:%M:%S UTC (%A)")
        try:
            target = current_utc.astimezone(ZoneInfo(tz))
        except Exception:
            target = current_utc.astimezone()
    else:
        target = current_utc.astimezone()
    if target.tzname() == "UTC":
        return current_utc.strftime("%Y-%m-%d %H:%M:%S UTC (%A)")
    local_str = target.strftime("%Y-%m-%d %H:%M:%S %Z (%A)")
    return f"{local_str} | UTC: {utc_str}"
