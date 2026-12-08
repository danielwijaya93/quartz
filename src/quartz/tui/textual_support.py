"""Shared setup for Quartz's inline Textual apps."""

from __future__ import annotations

import os
import sys
from typing import Any

DEFAULT_THEME = "ansi-dark"


def theme_name() -> str:
    """Theme for the dock; ANSI themes keep the terminal's own background and palette."""
    from textual.theme import BUILTIN_THEMES

    name = os.environ.get("QUARTZ_THEME", DEFAULT_THEME).strip()
    return name if name in BUILTIN_THEMES else DEFAULT_THEME


def use_stdout_driver() -> None:
    """Make Textual's inline driver paint to stdout instead of stderr.

    Textual hardcodes ``sys.__stderr__`` for inline apps. Quartz keeps stdout as
    the terminal stream (stderr stays free for logs and shell redirection), so
    swap the driver used by ``App.run(inline=True)`` before the app starts.
    """
    if sys.platform == "win32" or sys.__stdout__ is None:
        return
    from textual.drivers import linux_inline_driver

    base_driver = linux_inline_driver.LinuxInlineDriver
    if getattr(base_driver, "_quartz_stdout", False):
        return

    class _StdoutInlineDriver(base_driver):  # type: ignore[misc, valid-type]
        _quartz_stdout = True

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._file = sys.__stdout__

    linux_inline_driver.LinuxInlineDriver = _StdoutInlineDriver  # ty: ignore[invalid-assignment]
