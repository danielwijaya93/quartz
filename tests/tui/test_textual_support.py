"""Tests for the Textual setup shared by the dock and standalone modals."""

from __future__ import annotations

import sys

from quartz.tui.textual_support import StdoutInlineMixin, inline_driver_class, mouse_enabled


def test_inline_driver_class_subclasses_the_linux_driver() -> None:
    driver_class = inline_driver_class()
    if sys.platform == "win32" or sys.__stdout__ is None:
        assert driver_class is None
        return
    from textual.drivers.linux_inline_driver import LinuxInlineDriver

    assert driver_class is not None
    assert issubclass(driver_class, LinuxInlineDriver)
    assert driver_class is not LinuxInlineDriver


def test_mouse_is_opt_in(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("QUARTZ_MOUSE", raising=False)
    assert mouse_enabled() is False
    monkeypatch.setenv("QUARTZ_MOUSE", "on")
    assert mouse_enabled() is True
    monkeypatch.setenv("QUARTZ_MOUSE", "0")
    assert mouse_enabled() is False


def test_inline_apps_use_the_stdout_mixin() -> None:
    from quartz.tui.textual_dock import TextualDock
    from quartz.tui.textual_modals import _ModalHost

    assert issubclass(TextualDock, StdoutInlineMixin)
    assert issubclass(_ModalHost, StdoutInlineMixin)


async def test_inline_driver_paints_to_stdout() -> None:
    if sys.platform == "win32" or sys.__stdout__ is None or sys.__stdin__ is None:
        return
    from quartz.tui.textual_modals import OptionPicker, _ModalHost

    host = _ModalHost(OptionPicker("Pick", [("a", "A")]))
    driver = host._build_driver(False, True, False, (80, 24))
    assert driver._file is sys.__stdout__
