"""Semantic colour roles shared by the native TUI chrome and the Rich transcript.

The default theme maps every base colour onto the terminal's own 16-color
palette so the dock matches the user's shell. Named themes bring truecolor
accents while still letting the terminal own the background canvas.
"""

from __future__ import annotations

import dataclasses
import functools
import os

from rich.style import Style
from rich.theme import Theme as RichTheme

from quartz.settings import DEFAULT_THEME, load_settings

__all__ = [
    "ANSI_PALETTE",
    "DEFAULT_THEME",
    "THEME_NAMES",
    "Palette",
    "active_palette",
    "native_theme_names",
    "palette_for_name",
    "resolve_theme_name",
    "rich_theme",
    "set_active_palette",
    "theme_names",
    "uses_terminal_palette",
]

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
    """Rich styles for transcript and dock text."""

    brand: Style = _BRAND
    primary: Style = _PRIMARY
    secondary: Style = _SECONDARY
    accent: Style = _ACCENT
    muted: Style = _MUTED
    success: Style = _SUCCESS
    warning: Style = _WARNING
    error: Style = _ERROR


ANSI_PALETTE = Palette()

_TERMINAL_PALETTE_NAMES: frozenset[str] = frozenset(
    {DEFAULT_THEME, f"{DEFAULT_THEME}-light", "ansi-dark", "ansi-light"}
)


def _hex_palette(
    *,
    primary: str,
    secondary: str,
    accent: str,
    success: str,
    warning: str,
    error: str,
) -> Palette:
    return Palette(
        brand=Style(bold=True),
        primary=Style(color=primary),
        secondary=Style(color=secondary),
        accent=Style(color=accent, bold=True),
        muted=Style(dim=True),
        success=Style(color=success),
        warning=Style(color=warning, bold=True),
        error=Style(color=error, bold=True),
    )


_QUARTZ_COLOR_THEMES: tuple[str, ...] = (
    "quartz-teal",
    "quartz-blue",
    "quartz-violet",
    "quartz-rose",
    "quartz-amber",
    "quartz-emerald",
    "quartz-mono",
)

_NATIVE_PALETTES: dict[str, Palette] = {
    DEFAULT_THEME: ANSI_PALETTE,
    f"{DEFAULT_THEME}-light": ANSI_PALETTE,
    "quartz-teal": _hex_palette(
        primary="#2dd4bf",
        secondary="#5eead4",
        accent="#2dd4bf",
        success="#34d399",
        warning="#fbbf24",
        error="#f87171",
    ),
    "quartz-blue": _hex_palette(
        primary="#60a5fa",
        secondary="#93c5fd",
        accent="#60a5fa",
        success="#34d399",
        warning="#fbbf24",
        error="#f87171",
    ),
    "quartz-violet": _hex_palette(
        primary="#a78bfa",
        secondary="#c4b5fd",
        accent="#a78bfa",
        success="#34d399",
        warning="#fbbf24",
        error="#f87171",
    ),
    "quartz-rose": _hex_palette(
        primary="#fb7185",
        secondary="#fda4af",
        accent="#fb7185",
        success="#34d399",
        warning="#fbbf24",
        error="#f87171",
    ),
    "quartz-amber": _hex_palette(
        primary="#fbbf24",
        secondary="#fcd34d",
        accent="#fbbf24",
        success="#34d399",
        warning="#f59e0b",
        error="#f87171",
    ),
    "quartz-emerald": _hex_palette(
        primary="#34d399",
        secondary="#6ee7b7",
        accent="#34d399",
        success="#34d399",
        warning="#fbbf24",
        error="#f87171",
    ),
    "quartz-mono": _hex_palette(
        primary="#a1a1aa",
        secondary="#71717a",
        accent="#e4e7ec",
        success="#34d399",
        warning="#fbbf24",
        error="#f87171",
    ),
    "ansi-dark": ANSI_PALETTE,
    "ansi-light": ANSI_PALETTE,
    "catppuccin-mocha": _hex_palette(
        primary="#89b4fa",
        secondary="#cba6f7",
        accent="#94e2d5",
        success="#a6e3a1",
        warning="#f9e2af",
        error="#f38ba8",
    ),
    "catppuccin-latte": _hex_palette(
        primary="#1e66f5",
        secondary="#8839ef",
        accent="#179299",
        success="#40a02b",
        warning="#df8e1d",
        error="#d20f39",
    ),
    "dracula": _hex_palette(
        primary="#bd93f9",
        secondary="#ff79c6",
        accent="#8be9fd",
        success="#50fa7b",
        warning="#f1fa8c",
        error="#ff5555",
    ),
    "gruvbox": _hex_palette(
        primary="#83a598",
        secondary="#d3869b",
        accent="#8ec07c",
        success="#b8bb26",
        warning="#fabd2f",
        error="#fb4934",
    ),
    "monokai": _hex_palette(
        primary="#66d9ef",
        secondary="#ae81ff",
        accent="#a6e22e",
        success="#a6e22e",
        warning="#e6db74",
        error="#f92672",
    ),
    "nord": _hex_palette(
        primary="#88c0d0",
        secondary="#81a1c1",
        accent="#8fbcbb",
        success="#a3be8c",
        warning="#ebcb8b",
        error="#bf616a",
    ),
    "rose-pine": _hex_palette(
        primary="#31748f",
        secondary="#c4a7e7",
        accent="#9ccfd8",
        success="#9ccfd8",
        warning="#f6c177",
        error="#eb6f92",
    ),
    "solarized-dark": _hex_palette(
        primary="#268bd2",
        secondary="#6c71c4",
        accent="#2aa198",
        success="#859900",
        warning="#b58900",
        error="#dc322f",
    ),
    "solarized-light": _hex_palette(
        primary="#268bd2",
        secondary="#6c71c4",
        accent="#2aa198",
        success="#859900",
        warning="#b58900",
        error="#dc322f",
    ),
    "tokyo-night": _hex_palette(
        primary="#7aa2f7",
        secondary="#bb9af7",
        accent="#7dcfff",
        success="#9ece6a",
        warning="#e0af68",
        error="#f7768e",
    ),
}

THEME_NAMES: frozenset[str] = frozenset(_NATIVE_PALETTES)


def palette_for_name(name: str) -> Palette:
    """Resolve a theme name to a Rich Palette."""
    return _NATIVE_PALETTES.get(name, ANSI_PALETTE)


def native_theme_names() -> list[str]:
    """Every selectable theme, Quartz ANSI and color themes first."""
    quartz = [DEFAULT_THEME, f"{DEFAULT_THEME}-light", *_QUARTZ_COLOR_THEMES]
    return quartz + sorted(THEME_NAMES.difference(quartz))


theme_names = native_theme_names


def resolve_theme_name() -> str:
    """Pick the startup theme: explicit env var, then the saved preference, then default."""
    env_name = os.environ.get("QUARTZ_THEME", "").strip()
    if env_name:
        return env_name if env_name in THEME_NAMES else DEFAULT_THEME
    stored = load_settings().theme
    return stored if stored in THEME_NAMES else DEFAULT_THEME


def uses_terminal_palette(name: str) -> bool:
    """True when a theme draws its colours from the terminal instead of itself."""
    return name in _TERMINAL_PALETTE_NAMES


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


@functools.lru_cache(maxsize=32)
def _rich_theme_cached(source: Palette) -> RichTheme:
    styles: dict[str, str] = {}
    for name, role in _TRANSCRIPT_ROLES.items():
        color = getattr(source, role).color
        styles[name] = color.name if color is not None else name
    styles["markdown.code"] = f"bold {styles['cyan']}"
    return RichTheme(styles)


def rich_theme(palette: Palette | None = None) -> RichTheme:
    """A Rich theme that maps the markup colour names onto ``palette`` roles."""
    return _rich_theme_cached(palette or active_palette())
