"""Shared setup for Quartz's inline Textual apps."""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from textual.app import App
    from textual.driver import Driver

DEFAULT_THEME = "ansi-dark"
_MOUSE_VALUES = frozenset({"1", "true", "yes", "on"})


def theme_name() -> str:
    """Theme for the dock; ANSI themes keep the terminal's own background and palette."""
    from textual.theme import BUILTIN_THEMES

    name = os.environ.get("QUARTZ_THEME", DEFAULT_THEME).strip()
    return name if name in BUILTIN_THEMES else DEFAULT_THEME


def inline_driver_class() -> type[Driver] | None:
    """Return an inline driver that paints to stdout, or None when unsupported.

    Textual hardcodes ``sys.__stderr__`` for inline apps. Quartz keeps stdout as
    the terminal stream (stderr stays free for logs and shell redirection).
    ``App(driver_class=...)`` cannot do this because ``App._build_driver``
    hardcodes the platform inline driver for ``run(inline=True)``, so
    ``StdoutInlineMixin`` swaps it there instead.
    """
    if sys.platform == "win32" or sys.__stdout__ is None:
        return None
    from textual.drivers import linux_inline_driver

    class _StdoutInlineDriver(linux_inline_driver.LinuxInlineDriver):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._file = sys.__stdout__

    return _StdoutInlineDriver


class StdoutInlineMixin:
    """Route inline Textual output to stdout instead of Textual's hardcoded stderr."""

    def _build_driver(
        self,
        headless: bool,
        inline: bool,
        mouse: bool,
        size: tuple[int, int] | None,
    ) -> Driver:
        if not headless and inline and sys.platform != "win32":
            from textual import constants

            driver_class = inline_driver_class()
            if driver_class is not None:
                return driver_class(cast("App[Any]", self), debug=constants.DEBUG, mouse=mouse, size=size)
        return super()._build_driver(headless, inline, mouse, size)  # ty: ignore[missing-attribute]


def mouse_enabled() -> bool:
    """Whether mouse tracking is on. Off by default so terminal selection still works."""
    return os.environ.get("QUARTZ_MOUSE", "").strip().lower() in _MOUSE_VALUES
