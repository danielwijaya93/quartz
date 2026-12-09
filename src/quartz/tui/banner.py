"""Top banner formatting for Quartz's interactive prompt/TUI."""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path

from rich.text import Text

from quartz import get_version
from quartz.core.loop import TurnUsage
from quartz.tui.palette import ANSI_PALETTE, Palette

_SEP = " · "


@dataclasses.dataclass(frozen=True)
class BannerState:
    """Snapshot of session state rendered into the pinned top banner."""

    model: str
    effort: str | None
    cwd: str | Path
    usage: TurnUsage
    max_context_tokens: int
    bg_count: int = 0
    bg_jobs: tuple[str, ...] = ()
    version: str = dataclasses.field(default_factory=get_version)


def _fmt_k(n: int) -> str:
    """Format token counts compactly: k for thousands, M for millions.

    Examples: 0 -> "0", 500 -> "500", 12400 -> "12.4k", 128000 -> "128.0k",
    1000000 -> "1.0M", 1500000 -> "1.5M".
    """
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def _short_path(path: str | Path) -> str:
    """Render a path with the home directory collapsed to `~`."""
    text = str(path)
    try:
        home = str(Path.home())
    except (RuntimeError, OSError):
        return text
    if text == home:
        return "~"
    if text.startswith(home + os.sep):
        return "~" + text[len(home) :]
    return text


def _truncate_cwd(cwd: str, max_len: int) -> str:
    """Truncate a collapsed path to fit within ``max_len``, preserving the tail."""
    if len(cwd) <= max_len:
        return cwd
    if max_len <= 0:
        return ""
    if max_len == 1:
        return "…"
    return "…" + cwd[-(max_len - 1) :]


def _join_groups(groups: list[Text], palette: Palette = ANSI_PALETTE) -> Text:
    """Join styled groups with the banner separator."""
    joined = Text()
    for index, group in enumerate(groups):
        if index:
            joined.append(_SEP, style=palette.muted)
        joined.append_text(group)
    return joined


def _build_identity_groups(
    state: BannerState, cwd_text: str, palette: Palette = ANSI_PALETTE
) -> list[Text]:
    brand = Text()
    brand.append("quartz", style=palette.brand)
    brand.append(f" v{state.version}", style=palette.muted)
    show_effort = bool(state.effort) and not state.model.lower().endswith(f"-{state.effort.lower()}")
    model_label = f"{state.model} ({state.effort})" if show_effort else state.model
    model = Text(model_label, style=palette.accent)
    cwd = Text(cwd_text)
    return [brand, model, cwd]


def _build_metrics_groups(state: BannerState, palette: Palette = ANSI_PALETTE) -> list[Text]:
    # ctx / CH / cost intentionally absent from the pinned banner: /usage
    # reports them on demand. Only the live background-job count stays,
    # since no command surfaces it at a glance while idle.
    if state.bg_count > 0:
        return [Text(f"bg x{state.bg_count}", style=palette.warning)]
    return []


def _truncate_line(line: Text, max_width: int) -> Text:
    """Truncate to ``max_width`` terminal cells, adding an ellipsis when cut."""
    if line.cell_len <= max_width:
        return line
    if max_width <= 0:
        return Text()
    truncated = line.copy()
    truncated.truncate(max_width, overflow="ellipsis")
    return truncated


def _banner_lines(state: BannerState, width: int, palette: Palette = ANSI_PALETTE) -> list[Text]:
    clamped_width = max(1, int(width))
    cwd_text = _short_path(state.cwd)

    identity_groups = _build_identity_groups(state, cwd_text, palette)
    metrics_groups = _build_metrics_groups(state, palette)

    single_line = _join_groups(identity_groups + metrics_groups, palette)
    if single_line.cell_len <= clamped_width or not metrics_groups:
        return [_truncate_line(single_line, clamped_width)]

    # Narrow layout with a bg indicator: wrap into 2 lines, truncating
    # cwd first if line 1 overflows.
    prefix_line = _join_groups(identity_groups[:2], palette)
    avail_for_cwd = clamped_width - prefix_line.cell_len - len(_SEP)
    if avail_for_cwd >= 1 and len(cwd_text) > avail_for_cwd:
        cwd_text = _truncate_cwd(cwd_text, avail_for_cwd)
        identity_groups = _build_identity_groups(state, cwd_text, palette)

    return [
        _truncate_line(_join_groups(identity_groups, palette), clamped_width),
        _truncate_line(_join_groups(metrics_groups, palette), clamped_width),
    ]


def format_banner_text(state: BannerState, width: int, palette: Palette = ANSI_PALETTE) -> Text:
    """Render the banner as Rich Text for Textual widgets."""
    text = Text()
    for index, line in enumerate(_banner_lines(state, width, palette)):
        if index:
            text.append("\n")
        text.append_text(line)
    return text


def format_banner_plain(state: BannerState, width: int) -> list[str]:
    """Plain-text lines for tests and non-Textual rendering."""
    return [line.plain for line in _banner_lines(state, width)]
