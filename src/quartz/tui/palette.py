"""Semantic colour roles shared by the Textual chrome and the Rich transcript.

Textual themes repaint widgets, but most of what Quartz shows is Rich text
written into scrollback, where Textual CSS never reaches. Both sides therefore
read the same roles: widgets use CSS variables, Rich text uses these styles, and
switching ``App.theme`` repaints both. The default theme maps every base colour
onto the terminal's own palette, so the dock matches the user's shell.
"""

from __future__ import annotations

import dataclasses
import os
from typing import TYPE_CHECKING, Any

from rich.style import Style
from rich.theme import Theme as RichTheme
from textual.theme import BUILTIN_THEMES, Theme

from quartz.settings import DEFAULT_THEME, load_settings

if TYPE_CHECKING:
    from textual.app import App

__all__ = [
    "ANSI_PALETTE",
    "DEFAULT_THEME",
    "QUARTZ_THEMES",
    "Palette",
    "active_palette",
    "apply_theme",
    "palette_for",
    "register_themes",
    "resolve_theme_name",
    "rich_theme",
    "set_active_palette",
    "theme_names",
    "uses_terminal_palette",
]

# Ansi themes carry the terminal-native look; only the accent differs from
# Textual's stock pair so the prompt marker and the banner agree on one colour.
# Muted text needs a real ANSI colour too: Textual's ANSI default for
# `text-muted` is `ansi_default 50%`, and the alpha cannot composite over the
# terminal palette, so hints render as plain default text and disappear.
_MUTED_VARIABLES = {
    "text-muted": "ansi_bright_black",
    "text-disabled": "ansi_bright_black",
    "foreground-muted": "ansi_bright_black",
    "background-muted": "ansi_bright_black",
}

# A blurred (unfocused) highlight must still be visible: the stock ANSI themes
# map the blurred block cursor onto the terminal default, so a list whose
# companion search box holds focus shows a selected row in default-on-default
# and arrow-key navigation looks dead (see SearchablePicker / ModelPicker).
_CURSOR_VARIABLES = {
    "block-cursor-blurred-background": "ansi_blue",
    "block-cursor-blurred-foreground": "ansi_bright_white",
}


def _ansi_theme(source: str, name: str) -> Theme:
    base = BUILTIN_THEMES[source]
    return dataclasses.replace(
        base,
        name=name,
        accent="ansi_cyan",
        secondary="ansi_magenta",
        variables={**base.variables, **_MUTED_VARIABLES, **_CURSOR_VARIABLES},
    )


QUARTZ_THEMES: tuple[Theme, ...] = (
    _ansi_theme("ansi-dark", DEFAULT_THEME),
    _ansi_theme("ansi-light", f"{DEFAULT_THEME}-light"),
)

THEME_NAMES: frozenset[str] = frozenset(BUILTIN_THEMES) | {theme.name for theme in QUARTZ_THEMES}


_BRAND = Style(bold=True)
_PRIMARY = Style(color="blue")
_SECONDARY = Style(color="magenta")
_ACCENT = Style(color="cyan", bold=True)
_MUTED = Style(dim=True)
_SUCCESS = Style(color="green")
_WARNING = Style(color="yellow", bold=True)
_ERROR = Style(color="red", bold=True)


@dataclasses.dataclass(frozen=True)
class Palette:
    """Rich styles for transcript text, derived from the active Textual theme."""

    brand: Style = _BRAND
    primary: Style = _PRIMARY
    secondary: Style = _SECONDARY
    accent: Style = _ACCENT
    muted: Style = _MUTED
    success: Style = _SUCCESS
    warning: Style = _WARNING
    error: Style = _ERROR


ANSI_PALETTE = Palette()

_DEFAULT_TOKENS = frozenset({"", "default", "ansi_default", "auto", "transparent", "none"})


def _rich_color(variable: str | None) -> str | None:
    """Convert a Textual colour variable to a Rich colour, or None to inherit.

    Textual emits ``ansi_blue`` / ``ansi_default 50%``; Rich wants ``blue`` and
    has no alpha, so the token is unwrapped and a terminal default is dropped.
    """
    if not variable:
        return None
    token = variable.strip().split(" ", 1)[0]
    if token in _DEFAULT_TOKENS:
        return None
    return token[len("ansi_") :] if token.startswith("ansi_") else token


def palette_for(theme: Theme | None) -> Palette:
    """Build the transcript palette for ``theme`` (terminal defaults when None)."""
    if theme is None:
        return ANSI_PALETTE
    variables = theme.to_color_system().generate()

    def style(role: str, **flags: Any) -> Style:
        return Style(color=_rich_color(variables.get(role)), **flags)

    return Palette(
        brand=Style(bold=True),
        primary=style("primary"),
        secondary=style("secondary"),
        accent=style("accent", bold=True),
        muted=Style(dim=True),
        success=style("success"),
        warning=style("warning", bold=True),
        error=style("error", bold=True),
    )


def register_themes(app: App[Any]) -> None:
    """Make the Quartz themes available before ``app.theme`` is assigned."""
    for theme in QUARTZ_THEMES:
        app.register_theme(theme)


def resolve_theme_name() -> str:
    """Pick the startup theme: explicit env var, then the saved preference, then default.

    A set-but-invalid ``QUARTZ_THEME`` falls back to the default rather than the
    saved preference, so a typo in a script never silently ignores the script.
    """
    env_name = os.environ.get("QUARTZ_THEME", "").strip()
    if env_name:
        return env_name if env_name in THEME_NAMES else DEFAULT_THEME
    stored = load_settings().theme
    return stored if stored in THEME_NAMES else DEFAULT_THEME


def uses_terminal_palette(name: str) -> bool:
    """True when a theme draws its colours from the terminal instead of itself.

    The dock always composites onto the terminal's canvas; this only says where
    the accents come from. ANSI themes borrow the terminal's 16 colours, every
    other theme brings its own truecolor accents.
    """
    theme = BUILTIN_THEMES.get(name)
    if theme is None:
        theme = next((t for t in QUARTZ_THEMES if t.name == name), None)
    return bool(theme is not None and theme.ansi)


def theme_names() -> list[str]:
    """Every selectable theme, Quartz themes first."""
    quartz = [theme.name for theme in QUARTZ_THEMES]
    return quartz + sorted(THEME_NAMES.difference(quartz))


def apply_theme(app: App[Any], name: str) -> str:
    """Set ``app.theme`` when the name is known; returns the theme actually applied."""
    resolved = name if name in app.available_themes else DEFAULT_THEME
    app.theme = resolved
    return resolved


#: Transcript markup names -> palette roles. The renderers already speak in these
#: names, so a theme retints the scrollback without editing every call site.
_TRANSCRIPT_ROLES = {
    "cyan": "accent",
    "magenta": "accent",
    "green": "success",
    "yellow": "warning",
    "red": "error",
}

_active: Palette = ANSI_PALETTE


def active_palette() -> Palette:
    """The palette transcript output is currently rendered with."""
    return _active


def set_active_palette(palette: Palette) -> None:
    global _active
    _active = palette


def rich_theme(palette: Palette | None = None) -> RichTheme:
    """A Rich theme that maps the markup colour names onto ``palette`` roles."""
    source = palette or active_palette()
    styles: dict[str, str] = {}
    for name, role in _TRANSCRIPT_ROLES.items():
        color = getattr(source, role).color
        styles[name] = color.name if color is not None else name
    # Rich's default ``markdown.code`` is bold cyan on a black background,
    # which is near-unreadable on the light terminal palettes. Inline code
    # instead follows the accent role with no fill, so it reads on any
    # theme background while still standing out from plain text.
    styles["markdown.code"] = f"bold {styles['cyan']}"
    return RichTheme(styles)
