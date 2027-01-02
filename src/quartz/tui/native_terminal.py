"""Cross-platform raw-mode terminal lifecycle (POSIX + Windows VT100) and helpers."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import signal
import sys
import threading
import time
from collections.abc import Callable
from typing import Any, TextIO

from quartz.settings import DEFAULT_THEME as DEFAULT_THEME

logger = logging.getLogger(__name__)

_BRACKETED_PASTE_ON = "\x1b[?2004h"
_BRACKETED_PASTE_OFF = "\x1b[?2004l"
_KITTY_KEYS_ON = "\x1b[>1u"
_KITTY_KEYS_OFF = "\x1b[<u"
_STD_OUTPUT_HANDLE = -11
_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004

_WIN_EXT_KEYS: dict[str, bytes] = {
    "H": b"\x1b[A",  # Up
    "P": b"\x1b[B",  # Down
    "M": b"\x1b[C",  # Right
    "K": b"\x1b[D",  # Left
    "G": b"\x1b[H",  # Home
    "O": b"\x1b[F",  # End
    "I": b"\x1b[5~",  # PageUp
    "Q": b"\x1b[6~",  # PageDown
    "S": b"\x1b[3~",  # Delete
}


def theme_name() -> str:
    """Theme for the dock; ANSI themes keep the terminal's own background and palette."""
    from quartz.tui.palette import resolve_theme_name

    return resolve_theme_name()


def terminal_size(fallback: tuple[int, int] = (80, 24)) -> tuple[int, int]:
    """Return the terminal size the pty actually negotiated as ``(columns, lines)``."""
    stream = sys.__stdout__
    if stream is not None:
        try:
            size = os.get_terminal_size(stream.fileno())
        except AttributeError, OSError, ValueError:
            pass
        else:
            if size.columns > 0 and size.lines > 0:
                return size.columns, size.lines
    fallback_size = shutil.get_terminal_size(fallback)
    return fallback_size.columns, fallback_size.lines


def finish_dock_exit(rt: Any, *, interrupted: bool, auto_name: bool = True) -> None:
    """Auto-name an unnamed interactive session on clean exit, then print the resume footer."""
    if not interrupted and auto_name:
        from quartz.core.session_naming import EXIT_AUTO_NAME_TIMEOUT_S, auto_name_session_sync

        auto_name_session_sync(rt, timeout_s=EXIT_AUTO_NAME_TIMEOUT_S)
    if rt.messages:
        from rich.markup import escape

        from quartz.tui.render import console

        name = getattr(rt.active_session, "name", None)
        resume_arg = f'"{escape(name)}"' if name else escape(rt.active_session.id)
        console.print(f"[dim]Session {escape(rt.active_session.id)} saved · resume with: quartz -r {resume_arg}[/dim]")


def _enable_windows_vt() -> tuple[Any, int] | None:
    """Enable ANSI VT100 output processing on Windows consoles."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(_STD_OUTPUT_HANDLE)
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return None
        old_mode = int(mode.value)
        kernel32.SetConsoleMode(handle, old_mode | _ENABLE_VIRTUAL_TERMINAL_PROCESSING)
        return handle, old_mode
    except Exception:
        logger.debug("Could not enable Windows VT100 mode", exc_info=True)
        return None


def _restore_windows_vt(saved: tuple[Any, int] | None) -> None:
    if saved is None or sys.platform != "win32":
        return
    with contextlib.suppress(Exception):
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.SetConsoleMode(saved[0], saved[1])


def _translate_windows_key(ch: str, next_char: Callable[[], str]) -> bytes:
    """Translate a Windows ``msvcrt.getwch()`` character into VT100 bytes."""
    if ch in ("\x00", "\xe0"):
        code = next_char()
        return _WIN_EXT_KEYS.get(code, b"")
    return ch.encode("utf-8", errors="ignore")


class TerminalSession:
    """Manages raw stdin mode, bracketed paste, and resize events (POSIX + Windows)."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._stdin_fd: int | None = None
        self._old_termios: Any = None
        self._win_vt_saved: tuple[Any, int] | None = None
        self._bracketed_paste_enabled = False
        self._win_stop: threading.Event | None = None
        self._win_thread: threading.Thread | None = None
        self._previous_sigwinch: Any = None
        self._sigwinch_timer: asyncio.TimerHandle | None = None

    def enter(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        on_bytes: Callable[[bytes], None],
        on_resize: Callable[[], None],
    ) -> None:
        if sys.platform == "win32":
            self._enter_windows(loop, on_bytes=on_bytes, on_resize=on_resize)
            return
        if sys.stdin.isatty():
            import termios

            fd = sys.stdin.fileno()
            self._stdin_fd = fd
            self._old_termios = termios.tcgetattr(fd)
            raw = termios.tcgetattr(fd)
            raw[0] &= ~(termios.ICRNL | termios.IXON)
            raw[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG | termios.IEXTEN)
            raw[6][termios.VMIN] = 0
            raw[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSADRAIN, raw)
            self._write_raw(_BRACKETED_PASTE_ON + _KITTY_KEYS_ON)
            self._bracketed_paste_enabled = True

            def _read_posix() -> None:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    chunk = b""
                if not chunk:
                    with contextlib.suppress(Exception):
                        loop.remove_reader(fd)
                on_bytes(chunk)

            try:
                loop.add_reader(fd, _read_posix)
            except BaseException:
                if self._bracketed_paste_enabled:
                    self._write_raw(_KITTY_KEYS_OFF + _BRACKETED_PASTE_OFF)
                    self._bracketed_paste_enabled = False
                with contextlib.suppress(Exception):
                    termios.tcsetattr(fd, termios.TCSADRAIN, self._old_termios)
                self._old_termios = None
                self._stdin_fd = None
                raise
        self._install_sigwinch(loop, on_resize)

    def _enter_windows(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        on_bytes: Callable[[bytes], None],
        on_resize: Callable[[], None],
    ) -> None:
        self._win_vt_saved = _enable_windows_vt()
        if not sys.stdin.isatty():
            return
        self._write_raw(_BRACKETED_PASTE_ON)
        self._bracketed_paste_enabled = True
        stop = threading.Event()
        self._win_stop = stop
        last_size = terminal_size()

        def _win_loop() -> None:
            nonlocal last_size
            import msvcrt  # type: ignore[import-not-found]

            kbhit = getattr(msvcrt, "kbhit", None)
            getwch = getattr(msvcrt, "getwch", None)
            if not callable(kbhit) or not callable(getwch):
                return
            while not stop.is_set():
                if kbhit():
                    ch = str(getwch())
                    payload = _translate_windows_key(ch, lambda: str(getwch()))
                    if payload and not loop.is_closed():
                        with contextlib.suppress(RuntimeError):
                            loop.call_soon_threadsafe(on_bytes, payload)
                else:
                    cur_size = terminal_size()
                    if cur_size != last_size and not loop.is_closed():
                        last_size = cur_size
                        with contextlib.suppress(RuntimeError):
                            loop.call_soon_threadsafe(on_resize)
                    time.sleep(0.015)

        t = threading.Thread(target=_win_loop, name="quartz-win-input", daemon=True)
        self._win_thread = t
        t.start()

    def leave(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._sigwinch_timer is not None:
            self._sigwinch_timer.cancel()
            self._sigwinch_timer = None
        if self._win_stop is not None:
            self._win_stop.set()
            self._win_stop = None
        if self._win_thread is not None:
            self._win_thread.join(timeout=0.2)
            self._win_thread = None
        if self._bracketed_paste_enabled:
            self._write_raw(_KITTY_KEYS_OFF + _BRACKETED_PASTE_OFF if sys.platform != "win32" else _BRACKETED_PASTE_OFF)
            self._bracketed_paste_enabled = False
        if self._win_vt_saved is not None:
            _restore_windows_vt(self._win_vt_saved)
            self._win_vt_saved = None
        if self._stdin_fd is not None:
            with contextlib.suppress(Exception):
                loop.remove_reader(self._stdin_fd)
        if self._previous_sigwinch is not None:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGWINCH, self._previous_sigwinch)
            self._previous_sigwinch = None
        if self._stdin_fd is not None and self._old_termios is not None:
            import termios

            with contextlib.suppress(Exception):
                termios.tcsetattr(self._stdin_fd, termios.TCSADRAIN, self._old_termios)
        self._stdin_fd = None
        self._old_termios = None

    def _install_sigwinch(self, loop: asyncio.AbstractEventLoop, on_resize: Callable[[], None]) -> None:
        if not hasattr(signal, "SIGWINCH") or threading.current_thread() is not threading.main_thread():
            return
        try:
            self._previous_sigwinch = signal.getsignal(signal.SIGWINCH)

            def _apply() -> None:
                self._sigwinch_timer = None
                on_resize()

            def _schedule() -> None:
                if self._sigwinch_timer is not None:
                    self._sigwinch_timer.cancel()
                if not loop.is_closed():
                    self._sigwinch_timer = loop.call_later(0.016, _apply)

            def _on_sigwinch(_signum: int, _frame: Any) -> None:
                if not loop.is_closed():
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(_schedule)

            signal.signal(signal.SIGWINCH, _on_sigwinch)
        except ValueError, OSError:
            logger.debug("Could not install SIGWINCH handler", exc_info=True)

    def _write_raw(self, data: str) -> None:
        with contextlib.suppress(OSError, ValueError):
            self._stream.write(data)
            self._stream.flush()
