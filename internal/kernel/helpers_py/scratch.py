"""Scratch directory helper for throwaway scripts and intermediate data."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

__all__ = ["SCRATCH_DIR_ENV", "scratch"]

SCRATCH_DIR_ENV = "QUARTZ_SCRATCH_DIR"


def scratch() -> Path:
    """Return the active session's scratch directory, creating it on demand.

    Use this for throwaway scripts, intermediate data, or temporary outputs
    instead of polluting the project working directory.
    """
    env_path = os.environ.get(SCRATCH_DIR_ENV, "").strip()
    path = (
        Path(env_path).expanduser().resolve()
        if env_path
        else (Path(tempfile.gettempdir()) / "quartz-scratch").resolve()
    )
    path.mkdir(parents=True, exist_ok=True)
    return path
