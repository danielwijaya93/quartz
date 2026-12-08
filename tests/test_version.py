"""Tests for the unified Quartz versioning system."""

from __future__ import annotations

import subprocess
import sys

from quartz import __version__, get_version


def test_version_is_consistent() -> None:
    assert __version__ == get_version()


def test_cli_version_flag() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "quartz", "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"quartz {__version__}" in proc.stdout
