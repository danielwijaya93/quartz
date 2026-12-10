"""Shared setup for Quartz's inline Textual apps."""

from __future__ import annotations

import os
import shutil
import sys
from typing import TYPE_CHECKING, Any, cast

from quartz.settings import DEFAULT_THEME as DEFAULT_THEME  # re-exported for callers

if TYPE_CHECKING:
    from textual.app import App
    from textual.driver import Driver

_MOUSE_VALUES = frozenset({"1", "true", "yes", "on"})


def theme_name() -> str:
    """Theme for the dock; ANSI themes keep the terminal's own background and palette."""
    from quartz.tui.palette import resolve_theme_name

    return resolve_theme_name()


def terminal_size(fallback: tuple[int, int] = (80, 24)) -> tuple[int, int]:
    """Return the terminal size the pty actually negotiated as ``(columns, lines)``.

    ``shutil.get_terminal_size`` checks ``COLUMNS``/``LINES`` first, and an ssh
    client can leave those stale after a reconnect or a font change. The pty
    ioctl reports the size the server and client agreed on, so prefer it.
    """
    stream = sys.__stdout__
    if stream is not None:
        try:
            size = os.get_terminal_size(stream.fileno())
        except (AttributeError, OSError, ValueError):
            pass
        else:
            if size.columns > 0 and size.lines > 0:
                return size.columns, size.lines
    fallback_size = shutil.get_terminal_size(fallback)
    return fallback_size.columns, fallback_size.lines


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

        def _get_terminal_size(self) -> tuple[int, int]:
            # Textual's version reads COLUMNS/LINES first; a stale export would
            # lay out every frame wider than the terminal and wrap the chrome.
            return terminal_size()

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


def finish_dock_exit(rt: Any, *, interrupted: bool) -> None:
    """Auto-name an unnamed interactive session on clean exit, then print the resume footer."""
    if not interrupted:
        from quartz.core.session_naming import auto_name_session_sync

        auto_name_session_sync(rt)
    if rt.messages:
        from rich.markup import escape

        from quartz.tui.render import console

        name = getattr(rt.active_session, "name", None)
        resume_arg = f'"{escape(name)}"' if name else escape(rt.active_session.id)
        console.print(
            f"[dim]Session {escape(rt.active_session.id)} saved · "
            f"resume with: quartz -r {resume_arg}[/dim]"
        )
