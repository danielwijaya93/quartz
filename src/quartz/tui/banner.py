"""Bottom banner formatting for Quartz's interactive prompt/TUI.

One line: cwd (+ git branch) left-aligned, model (+ effort) right-aligned.
"""

from __future__ import annotations

import dataclasses
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING

from rich.cells import cell_len
from rich.text import Text

from quartz.tui.palette import ANSI_PALETTE, Palette

if TYPE_CHECKING:
    from quartz.core.loop import TurnUsage

_SEP = " · "
_BRANCH_CACHE: dict[str, tuple[float, str]] = {}
_BRANCH_CACHE_MAX = 8
_BRANCH_TTL = 5.0


@dataclasses.dataclass(frozen=True)
class BannerState:
    """Snapshot rendered into the pinned bottom banner.

    ``branch=None`` auto-detects from ``cwd``; pass ``""`` to force none.
    """

    model: str
    effort: str | None
    cwd: str | Path
    usage: TurnUsage
    max_context_tokens: int
    bg_count: int = 0
    bg_jobs: tuple[str, ...] = ()
    branch: str | None = None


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
    except RuntimeError, OSError:
        return text
    if text == home:
        return "~"
    if text.startswith(home + os.sep):
        return "~" + text[len(home) :]
    return text


def _truncate_cwd(cwd: str, max_len: int) -> str:
    """Truncate a collapsed path to fit within ``max_len`` terminal cells, preserving the tail."""
    if cell_len(cwd) <= max_len:
        return cwd
    if max_len <= 0:
        return ""
    if max_len == 1:
        return "…"
    budget = max_len - 1
    used = 0
    kept: list[str] = []
    for ch in reversed(cwd):
        w = max(0, cell_len(ch))
        if used + w > budget:
            break
        kept.append(ch)
        used += w
    return "…" + "".join(reversed(kept))


def _sanitize_branch(branch: str | None) -> str | None:
    """Return a one-line branch name, or ``None`` when unusable for display."""
    if branch is None:
        return None
    text = branch.strip()
    if not text:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return None
    return text


def _git_branch(cwd: str | Path) -> str | None:
    """Branch of the repo containing ``cwd``, read from ``.git/HEAD`` directly.

    No subprocess: the banner rebuilds on a 0.1 s tick. Detached HEAD, an
    unborn branch, a non-repo, and an unreadable ``.git`` all yield ``None``.
    """
    try:
        start = Path(cwd)
    except OSError, RuntimeError, ValueError:
        return None
    for directory in (start, *start.parents):
        dot_git = directory / ".git"
        try:
            if dot_git.is_dir():
                head_path = dot_git / "HEAD"
            elif dot_git.is_file():
                # Linked worktree: .git is a file pointing at the real git dir.
                pointer = dot_git.read_text(encoding="utf-8").strip()
                if not pointer.startswith("gitdir:"):
                    return None
                target = Path(pointer[len("gitdir:") :].strip())
                git_dir = target if target.is_absolute() else directory / target
                head_path = git_dir / "HEAD"
            else:
                continue
            head = head_path.read_text(encoding="utf-8").strip()
        except OSError, RuntimeError, UnicodeDecodeError, ValueError:
            return None
        if head.startswith("ref:"):
            ref = head[len("ref:") :].strip()
            if ref.startswith("refs/heads/"):
                return _sanitize_branch(ref[len("refs/heads/") :])
        return None
    return None


def branch_for(cwd: str | Path) -> str:
    """Branch for the banner (``""`` when none); re-reads every 5 s per cwd."""
    key = str(cwd)
    now = time.monotonic()
    hit = _BRANCH_CACHE.get(key)
    if hit is not None and now - hit[0] < _BRANCH_TTL:
        return hit[1]
    branch = _git_branch(cwd) or ""
    if len(_BRANCH_CACHE) >= _BRANCH_CACHE_MAX and key not in _BRANCH_CACHE:
        _BRANCH_CACHE.pop(next(iter(_BRANCH_CACHE)))
    _BRANCH_CACHE[key] = (now, branch)
    return branch


def _join_groups(groups: list[Text], palette: Palette = ANSI_PALETTE) -> Text:
    """Join styled groups with the banner separator."""
    joined = Text()
    for index, group in enumerate(groups):
        if index:
            joined.append(_SEP, style=palette.muted)
        joined.append_text(group)
    return joined


def _model_label(state: BannerState) -> str:
    show_effort = bool(state.effort) and not state.model.lower().endswith(f"-{state.effort.lower()}")
    return f"{state.model} · {state.effort}" if show_effort else state.model


def _build_left_groups(cwd_text: str, branch: str | None, palette: Palette = ANSI_PALETTE) -> list[Text]:
    groups = [Text(cwd_text)]
    if branch:
        groups.append(Text(branch, style=palette.brand))
    return groups


def _build_right_groups(
    state: BannerState,
    palette: Palette = ANSI_PALETTE,
    *,
    include_jobs_hint: bool = True,
) -> list[Text]:
    # ctx / CH / cost intentionally absent from the pinned banner: /usage
    # reports them on demand. Only the live background-job count stays,
    # since no command surfaces it at a glance while idle.
    groups = [Text(_model_label(state), style=palette.accent)]
    if state.bg_count > 0:
        groups.append(Text(f"bg x{state.bg_count}", style=palette.warning))
        if include_jobs_hint:
            groups.append(Text("/jobs", style="dim"))
    return groups


def _pad_between(left: Text, right: Text, width: int) -> Text:
    """One line: ``left`` at column 0, ``right`` flush to ``width``."""
    gap = width - left.cell_len - right.cell_len
    line = Text()
    line.append_text(left)
    if gap > 0:
        line.append(" " * gap)
    line.append_text(right)
    return line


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
    branch = _sanitize_branch(state.branch) if state.branch is not None else _git_branch(state.cwd)

    left = _join_groups(_build_left_groups(cwd_text, branch, palette), palette)
    right = _join_groups(_build_right_groups(state, palette, include_jobs_hint=True), palette)
    if not right.plain:
        return [_truncate_line(left, clamped_width)]
    if left.cell_len + right.cell_len + 1 <= clamped_width:
        return [_pad_between(left, right, clamped_width)]

    # Narrow terminal: drop the /jobs hint first before dropping branch or cwd.
    if state.bg_count > 0:
        right = _join_groups(_build_right_groups(state, palette, include_jobs_hint=False), palette)
        if left.cell_len + right.cell_len + 1 <= clamped_width:
            return [_pad_between(left, right, clamped_width)]

    # Narrow terminal: still one line. Drop the branch first, then the
    # cwd gives up its head, before anything else is cut.
    avail = clamped_width - right.cell_len - 1
    if avail >= 1:
        room_for_cwd = avail - (cell_len(_SEP) + cell_len(branch) if branch else 0)
        if branch and room_for_cwd < 4:
            branch = None
            left = _join_groups(_build_left_groups(cwd_text, branch, palette), palette)
            room_for_cwd = avail
        if room_for_cwd >= 1 and cell_len(cwd_text) > room_for_cwd:
            cwd_text = _truncate_cwd(cwd_text, room_for_cwd)
            left = _join_groups(_build_left_groups(cwd_text, branch, palette), palette)
        if left.cell_len + right.cell_len + 1 <= clamped_width:
            return [_pad_between(left, right, clamped_width)]

    # Even a 1-cell cwd plus the right side overflows: keep the tail
    # (the model end) and cut the joined plain text from the left.
    plain = f"{left.plain} {right.plain}"
    return [Text(_truncate_cwd(plain, clamped_width), style=palette.accent)]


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
