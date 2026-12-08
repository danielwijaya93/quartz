"""Screen pickers for slash commands: await the dock, else run a standalone app.

The dock path is a plain ``await``: command handlers run inside a Textual worker,
so ``push_screen_wait`` is legal and no thread has to be blocked. The standalone
path is only for the line REPL, which has no app running.
"""

from __future__ import annotations

from quartz.tui.render import get_active_dock


async def _pick_option(
    title: str, options: list[tuple[str, str]], current: str | None = None
) -> str | None:
    """Generic arrow-key picker (Up/Down, Enter, Esc) returning the chosen value."""
    dock = get_active_dock()
    if dock is not None:
        from quartz.tui.textual_modals import OptionPicker

        return await dock.ask(OptionPicker(title, options, current))
    if not options:
        return None
    from quartz.tui.textual_modals import run_standalone_option_picker

    return run_standalone_option_picker(title, options, current)


async def _pick_searchable_option(
    title: str,
    options: list[tuple[str, str]],
    current: str | None = None,
    *,
    allow_custom: bool = True,
    max_visible: int = 15,
) -> str | None:
    """Filterable picker for large option lists (type to filter, arrows, Enter, Esc)."""
    dock = get_active_dock()
    if dock is not None:
        from quartz.tui.textual_modals import SearchablePicker

        return await dock.ask(
            SearchablePicker(title, options, current, allow_custom=allow_custom, max_visible=max_visible)
        )
    from quartz.tui.textual_modals import run_standalone_searchable_picker

    return run_standalone_searchable_picker(
        title, options, current, allow_custom=allow_custom, max_visible=max_visible
    )


async def _prompt_input(label: str, *, secret: bool = False, default: str = "") -> str | None:
    """Prompt for a single line of text (optionally masked); returns None on cancel."""
    dock = get_active_dock()
    if dock is not None:
        from quartz.tui.textual_modals import TextPrompt

        return await dock.ask(TextPrompt(label, secret=secret, default=default))
    from quartz.tui.textual_modals import run_standalone_text_prompt

    return run_standalone_text_prompt(label, secret=secret, default=default)


async def _pick_theme(current: str) -> str | None:
    """Theme list with live preview; returns the chosen name, or None on cancel."""
    dock = get_active_dock()
    if dock is not None:
        from quartz.tui.textual_modals import ThemePicker

        return await dock.ask(ThemePicker(current))
    from quartz.tui.textual_modals import run_standalone_theme_picker

    return run_standalone_theme_picker(current)
