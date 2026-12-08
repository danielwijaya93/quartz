"""Terminal size detection: the pty wins over a stale COLUMNS/LINES export."""

from __future__ import annotations

import fcntl
import os
import pty
import struct
import termios
from typing import Any

import pytest

from quartz.tui.textual_support import inline_driver_class, terminal_size


def _tty_with_size(columns: int, lines: int) -> Any:
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", lines, columns, 0, 0))
    return master, slave, os.fdopen(slave, "w", buffering=1)


def test_terminal_size_ignores_columns_env_when_a_tty_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    master, _slave, stream = _tty_with_size(33, 11)
    monkeypatch.setenv("COLUMNS", "99")
    monkeypatch.setenv("LINES", "77")
    monkeypatch.setattr("sys.__stdout__", stream)
    try:
        assert terminal_size() == (33, 11)
    finally:
        stream.close()
        os.close(master)


def test_terminal_size_falls_back_to_env_without_a_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.__stdout__", None)
    monkeypatch.setenv("COLUMNS", "72")
    monkeypatch.setenv("LINES", "30")
    assert terminal_size() == (72, 30)


def test_inline_driver_reports_the_tty_size(monkeypatch: pytest.MonkeyPatch) -> None:
    driver_cls = inline_driver_class()
    assert driver_cls is not None
    monkeypatch.setattr("quartz.tui.textual_support.terminal_size", lambda: (91, 41))
    # Called unbound: the override must not read the COLUMNS-first shutil path.
    assert driver_cls._get_terminal_size(None) == (91, 41)  # ty: ignore[unresolved-attribute]
