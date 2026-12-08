"""Slash-command pickers: use the running dock, else a standalone Textual modal."""

from __future__ import annotations

from quartz.tui.render import get_active_dock


def _pick_option(
    title: str, options: list[tuple[str, str]], current: str | None = None
) -> str | None:
    """Generic inline arrow-key picker (Up/Down, Enter, Esc) returning the chosen value."""
    dock = get_active_dock()
    if dock is not None:
        return dock.pick_option(title, options, current=current)
    if not options:
        return None
    from quartz.tui.textual_modals import run_standalone_option_picker

    return run_standalone_option_picker(title, options, current)


def _pick_searchable_option(
    title: str,
    options: list[tuple[str, str]],
    current: str | None = None,
    *,
    allow_custom: bool = True,
    max_visible: int = 15,
) -> str | None:
    """Filterable inline picker for large option lists (type to filter, arrows, Enter, Esc)."""
    dock = get_active_dock()
    if dock is not None:
        return dock.pick_searchable_option(
            title,
            options,
            current=current,
            allow_custom=allow_custom,
            max_visible=max_visible,
        )
    from quartz.tui.textual_modals import run_standalone_searchable_picker

    return run_standalone_searchable_picker(
        title,
        options,
        current,
        allow_custom=allow_custom,
        max_visible=max_visible,
    )


def _prompt_input(label: str, *, secret: bool = False, default: str = "") -> str | None:
    """Prompt for a single line of text (optionally masked); returns None on cancel."""
    dock = get_active_dock()
    if dock is not None:
        return dock.prompt_input(label, secret=secret, default=default)
    from quartz.tui.textual_modals import run_standalone_text_prompt

    return run_standalone_text_prompt(label, secret=secret, default=default)


def _pick_theme(current: str) -> str | None:
    """Theme list with live preview; returns the chosen name, or None on cancel."""
    dock = get_active_dock()
    if dock is not None:
        return dock.pick_theme(current)
    from quartz.tui.textual_modals import run_standalone_theme_picker

    return run_standalone_theme_picker(current)
