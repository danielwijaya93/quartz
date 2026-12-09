"""Styled cell summary chips, verb-bucketed turn summaries, and todo panel."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.console import Group
from rich.style import Style
from rich.text import Text

from quartz.kernel.actions import classify_cell_actions
from quartz.kernel.intent import cell_detail_labels, describe_cell_actions, describe_cell_intent
from quartz.tui.palette import active_palette

if TYPE_CHECKING:
    from quartz.kernel.client import CellResult

_CATEGORY_TO_BUCKET: dict[str, str] = {
    "read": "explore",
    "find": "explore",
    "list_dir": "explore",
    "edit": "edit",
    "run": "run",
    "mcp": "mcp",
}

_BUCKET_LABELS: dict[str, tuple[str, str]] = {
    "explore": ("Explored", "file"),
    "edit": ("Edited", "file"),
    "run": ("Ran", "command"),
    "mcp": ("Called", "tool"),
}

_EVIDENCE_PREFIXES: dict[str, tuple[str, ...]] = {
    "explore": ("Read ", "Find ", "Search ", "List "),
    "edit": ("Edit ", "Write "),
    "run": ("Run ",),
    "mcp": ("MCP ", "Calling "),
}

_MAX_EVIDENCE_PER_BUCKET = 3
_MAX_EVIDENCE_CHARS = 110


def _bucket_style(bucket_name: str) -> Style:
    """Return the theme-aware foreground style for an aggregated tool bucket."""
    palette = active_palette()
    if bucket_name == "explore":
        return Style(color=palette.accent.color)
    if bucket_name == "edit":
        return palette.success
    if bucket_name == "mcp":
        return palette.secondary
    return palette.primary


def _bucket_evidence(label: str, bucket: str) -> str:
    """Strip a detail label's verb prefix down to its evidence noun phrase."""
    for prefix in _EVIDENCE_PREFIXES.get(bucket, ()):
        if label.startswith(prefix):
            return label[len(prefix) :].strip(" \u00b7")
    return label


def _render_compact_cell_summary(
    index: int, code: str, res: CellResult, duration: float
) -> Text:
    """Render a styled 1-line summary chip for an executed ipython cell."""
    palette = active_palette()
    out_text = res.format_for_model().strip()
    out_lines = out_text.splitlines() if out_text and out_text != "(ok, no output)" else []
    intent = describe_cell_intent(code)

    line = Text()
    if res.ok:
        categories = classify_cell_actions(code) or ["run"]
        bucket_name = _CATEGORY_TO_BUCKET.get(categories[0], "run")
        out_summary = (
            f"{len(out_lines)} lines out"
            if len(out_lines) > 1
            else (out_lines[0][:50] if out_lines else "no output")
        )
        line.append("· ", style=palette.success)
        line.append(f"#{index} · ", style="dim")
        line.append(intent, style=_bucket_style(bucket_name))
        line.append(f" · {out_summary} · {duration:.2f}s", style="dim")
        return line

    err_lines = [ln.strip() for ln in (res.stderr or out_text).splitlines() if ln.strip()]
    err_preview = err_lines[-1][:70] if err_lines else "error"
    line.append("× ", style=palette.error)
    line.append(f"#{index} · ", style="dim")
    line.append(f"{intent} · {err_preview}", style=palette.error)
    line.append(f" · {duration:.2f}s", style="dim")
    return line


def format_compact_cell_summary(
    index: int, code: str, res: CellResult, duration: float
) -> str:
    """Format a 1-line collapsible summary chip for an executed ipython cell."""
    return _render_compact_cell_summary(index, code, res, duration).plain


def format_grouped_cell_summary(
    entries: list[tuple[int, str, CellResult, float]],
) -> Group:
    """Format a summary for 1 or more consecutive ipython cells.

    Single entry: one compact chip line. Multi entry: verb-bucketed
    aggregation (see `format_aggregated_cell_summary`) — this name is kept
    for replay/buffer callers that flush whole runs.
    """
    if len(entries) == 1:
        idx, code, res, duration = entries[0]
        return Group(_render_compact_cell_summary(idx, code, res, duration))
    return format_aggregated_cell_summary(entries)


def format_aggregated_cell_summary(
    entries: list[tuple[int, str, CellResult, float]],
) -> Group:
    """Aggregate a whole window of cells into verb-bucketed summary lines.

    Entries are grouped by logical bucket (Explored/Edited/Ran/Called) in
    first-seen order. Each bucket shows a count, concrete evidence from
    `cell_detail_labels`, and any failure count (warning). A single entry keeps
    the exact compact chip format. Never raises: unclassifiable cells fall
    back to verbatim per-cell lines.
    """
    if not entries:
        return Group()
    if len(entries) == 1:
        idx, code, res, duration = entries[0]
        return Group(_render_compact_cell_summary(idx, code, res, duration))

    try:
        return _format_aggregated_entries(entries)
    except Exception:
        palette = active_palette()
        lines: list[Text] = []
        for idx, code, res, _dur in entries:
            line = Text("  ")
            line.append("\u2713" if res.ok else "\u2717", style=palette.success if res.ok else palette.error)
            line.append(
                f" #{idx} · {describe_cell_actions(code)}",
                style="dim" if res.ok else palette.error,
            )
            lines.append(line)
        return Group(*lines)


def _format_aggregated_entries(entries: list[tuple[int, str, CellResult, float]]) -> Group:
    class _Bucket:
        __slots__ = ("count", "evidence", "failures")

        def __init__(self) -> None:
            self.count = 0
            self.evidence: list[str] = []
            self.failures = 0

    buckets: dict[str, _Bucket] = {}
    order: list[str] = []
    for _idx, code, res, _dur in entries:
        categories = classify_cell_actions(code) or ["run"]
        bucket_name = _CATEGORY_TO_BUCKET.get(categories[0], "run")
        if bucket_name not in buckets:
            buckets[bucket_name] = _Bucket()
            order.append(bucket_name)
        bucket = buckets[bucket_name]
        bucket.count += 1
        if not res.ok:
            bucket.failures += 1
            continue
        if len(bucket.evidence) < _MAX_EVIDENCE_PER_BUCKET:
            labels = cell_detail_labels(code)
            details = ", ".join(_bucket_evidence(label, bucket_name) for label in labels if label)
            if details and details not in bucket.evidence:
                bucket.evidence.append(details)

    palette = active_palette()
    lines: list[Text] = []
    for bucket_name in order:
        bucket = buckets[bucket_name]
        verb, noun = _BUCKET_LABELS.get(bucket_name, ("Ran", "command"))
        head = f"{verb} {bucket.count} {noun}" + ("s" if bucket.count != 1 else "")
        line = Text()
        line.append(f"\u25cf {head}", style=_bucket_style(bucket_name))
        if bucket.evidence:
            joined = " · ".join(bucket.evidence)
            if len(joined) > _MAX_EVIDENCE_CHARS:
                joined = joined[:_MAX_EVIDENCE_CHARS].rstrip() + "\u2026"
            line.append(f" ({joined})", style="dim")
        if bucket.failures:
            # Footer-only failure signaling: a bucket with one failed read
            # among many successes must not paint the whole line red —
            # that reads as an alarm for routine exploratory errors the
            # model routinely absorbs. The count lives in the footer (and
            # per-bucket below, in warning); red is never used here.
            line.append(f" {bucket.failures} failed", style=palette.warning)
        lines.append(line)

    total_failed = sum(1 for _i, _c, res, _d in entries if not res.ok)
    total_dur = sum(d for _i, _c, _r, d in entries)
    footer = Text(f"  {len(entries)} cells \u00b7 {total_dur:.2f}s", style="dim")
    if total_failed:
        footer.append(" \u00b7 ", style="dim")
        footer.append(f"{total_failed} failed", style=palette.warning)
    lines.append(footer)
    return Group(*lines)


def render_todo_panel(todos: list[dict[str, str]]) -> list[Text]:
    """Render the pinned task list: `x/y steps` header plus one line per item."""
    from quartz.core.todo import TodoStatus, count_completed

    if not todos:
        return []
    palette = active_palette()
    done = count_completed(todos)
    count_style = palette.success if done == len(todos) else Style(color=palette.accent.color)
    header = Text()
    header.append(f"{done}/{len(todos)}", style=count_style)
    header.append(" steps", style="dim")
    lines: list[Text] = [header]
    for item in todos:
        text = item.get("text", "")
        status = item.get("status", TodoStatus.PENDING.value)
        if status == TodoStatus.COMPLETED.value:
            line = Text("  ")
            line.append("\u2713 ", style=palette.success)
            line.append(text, style="dim")
            lines.append(line)
        elif status == TodoStatus.ACTIVE.value:
            lines.append(Text(f"  \u25cf {text}", style=palette.warning))
        else:
            line = Text("  ")
            line.append("\u25cb ", style="dim")
            line.append(text)
            lines.append(line)
    return lines
