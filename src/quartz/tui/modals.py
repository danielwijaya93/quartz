"""Screen pickers for slash commands: await the dock, else run a standalone app.

The dock path is a plain ``await``: command handlers run inside a Textual worker,
so ``push_screen_wait`` is legal and no thread has to be blocked. The standalone
path is only for the line REPL (Windows has no inline driver), which has no app.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

from quartz import herdr
from quartz.tui.form_prompt import FormField, FormPrompt, TextPrompt
from quartz.tui.model_picker import ModelPicker
from quartz.tui.render import get_active_dock
from quartz.tui.textual_modals import (
    OptionPicker,
    SearchablePicker,
    ThemePicker,
    run_standalone_async,
)


def screen_title(screen: Any) -> str | None:
    """One-line label for a modal, used for the Herdr ``blocked`` report."""
    for attr in ("_title", "_label", "TITLE"):
        value = getattr(screen, attr, None)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    name = re.sub(r"(?<!^)(?=[A-Z])", " ", type(screen).__name__).strip()
    return " ".join(name.split()) or None


async def _ask(screen: Any) -> Any:
    """Await a modal inside the live dock, or spin up a throwaway app for it.

    A modal is quartz waiting on a person, which is exactly Herdr's ``blocked``.
    """
    dock = get_active_dock()
    herdr.blocked(screen_title(screen))
    try:
        return await dock.ask(screen) if dock is not None else await run_standalone_async(screen)
    finally:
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
    return await _ask(OptionPicker(title, options, current))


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
        SearchablePicker(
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
) -> str | None:
    """Prompt for a single line of text (optionally masked); returns None on cancel."""
    return await _ask(
        TextPrompt(label, secret=secret, default=default, title=title, placeholder=placeholder)
    )


async def _prompt_form(title: str, fields: Sequence[FormField]) -> dict[str, str] | None:
    """Prompt for multiple single-line fields in one flat inline form; returns None on cancel."""
    result = await _ask(FormPrompt(title, fields))
    return result if isinstance(result, dict) else None


async def _pick_theme(current: str) -> str | None:
    """Theme list with live preview; returns the chosen name, or None on cancel."""
    return await _ask(ThemePicker(current))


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
        ModelPicker(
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
