"""Screen pickers for slash commands: await NativeDock, else run standalone."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

from quartz import herdr
from quartz.tui.native_modals import (
    FormField as FormField,
)
from quartz.tui.native_modals import (
    NativeOptionPicker,
    NativeSearchablePicker,
    NativeTextPrompt,
    NativeThemePicker,
    run_standalone_async,
)
from quartz.tui.native_pickers import NativeFormPrompt, NativeModelPicker
from quartz.tui.render import get_active_dock


def screen_title(screen: Any) -> str | None:
    """One-line label for a modal, used for the Herdr ``blocked`` report."""
    for attr in ("_title", "_label", "TITLE"):
        value = getattr(screen, attr, None)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    name = re.sub(r"(?<!^)(?=[A-Z])", " ", type(screen).__name__).strip()
    return " ".join(name.split()) or None


async def _ask(screen: Any, *, report_blocked: bool = False) -> Any:
    """Await a modal inside the live dock, or run it standalone inline.

    User-initiated slash-command modals do not emit ``herdr.blocked`` by default;
    pass ``report_blocked=True`` only for agent-initiated prompts that genuinely
    wait on user input.
    """
    dock = get_active_dock()
    if report_blocked:
        herdr.blocked(screen_title(screen))
    try:
        return await dock.ask(screen) if dock is not None else await run_standalone_async(screen)
    finally:
        if report_blocked:
            if dock is not None and getattr(dock, "_turn_running", False):
                herdr.working()
            else:
                herdr.idle()


async def _pick_option(
    title: str,
    options: Sequence[tuple[str, str] | tuple[str, str, str]],
    current: str | None = None,
) -> str | None:
    """Generic arrow-key picker (Up/Down, Enter, Esc) returning the chosen value."""
    return await _ask(NativeOptionPicker(title, options, current))


async def _pick_searchable_option(
    title: str,
    options: list[tuple[str, str]],
    current: str | None = None,
    *,
    allow_custom: bool = True,
    max_visible: int = 15,
    search_texts: dict[str, str] | None = None,
    details: dict[str, str] | None = None,
) -> str | None:
    """Filterable picker for large option lists (type to filter, arrows, Enter, Esc)."""
    return await _ask(
        NativeSearchablePicker(
            title,
            options,
            current,
            allow_custom=allow_custom,
            max_visible=max_visible,
            search_texts=search_texts,
            details=details,
        )
    )


async def _prompt_input(
    label: str,
    *,
    secret: bool = False,
    default: str = "",
    title: str | None = None,
    placeholder: str = "",
    strip: bool = True,
) -> str | None:
    """Prompt for a single line of text (optionally masked); returns None on cancel."""
    return await _ask(
        NativeTextPrompt(
            label,
            secret=secret,
            default=default,
            title=title,
            placeholder=placeholder,
            strip=strip,
        )
    )


async def _prompt_form(title: str, fields: Sequence[FormField]) -> dict[str, str] | None:
    """Prompt for multiple single-line fields in one flat inline form; returns None on cancel."""
    result = await _ask(NativeFormPrompt(title, fields))
    return result if isinstance(result, dict) else None


async def _pick_theme(current: str) -> str | None:
    """Theme list with live preview; returns the chosen name, or None on cancel."""
    return await _ask(NativeThemePicker(current))


async def _pick_model_and_effort(
    title: str,
    models: list[str],
    *,
    efforts_for: Callable[[str], list[str]],
    default_effort_for: Callable[[str], str],
    current_model: str | None = None,
    allow_custom: bool = True,
) -> tuple[str, str] | None:
    """Searchable model picker with inline ←/→ reasoning effort cycling."""
    result = await _ask(
        NativeModelPicker(
            title,
            models,
            efforts_for=efforts_for,
            default_effort_for=default_effort_for,
            current_model=current_model,
            allow_custom=allow_custom,
        )
    )
    if isinstance(result, tuple) and len(result) == 2:
        return str(result[0]), str(result[1])
    return None
