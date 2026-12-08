"""Smoke tests: does the product boot at all?

Deliberately shallow. These assert exit codes and entry points, never behavior --
if one of these fails, nothing else in the suite is worth reading.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"


def _run(args: list[str], timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(SRC), "NO_COLOR": "1", "TERM": "dumb"}
    return subprocess.run(
        [sys.executable, *args], capture_output=True, text=True, env=env, cwd=str(REPO_ROOT), timeout=timeout
    )


def test_package_and_entry_point_import() -> None:
    """A packaging regression must fail here, not in a user's terminal."""
    result = _run(["-c", "import quartz, quartz.cli.app; print(quartz.__version__)"])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().count(".") == 2


def test_module_version_flag_exits_zero() -> None:
    result = _run(["-m", "quartz", "--version"])
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("quartz ")


def test_module_help_flag_exits_zero() -> None:
    result = _run(["-m", "quartz", "--help"])
    assert result.returncode == 0, result.stderr
    assert "-p" in result.stdout


def test_installed_console_script_runs() -> None:
    """`uv tool install` is the only way users get `quartz`; prove the shim works."""
    binary = shutil.which("quartz")
    if binary is None:
        import pytest

        pytest.skip("console script not installed in this environment")
    result = subprocess.run(
        [binary, "--version"], capture_output=True, text=True, timeout=120, env={**os.environ, "NO_COLOR": "1"}
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("quartz ")
