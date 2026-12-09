"""Terminal rendering, Markdown streaming, cell summaries, and turn progress."""

from __future__ import annotations

import threading
import time as time
from collections import Counter
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from rich.console import Console, Group
from rich.style import Style
from rich.text import Text

from quartz.core.pricing import format_cost_usd
from quartz.kernel.actions import classify_cell_actions
from quartz.kernel.intent import cell_detail_labels, describe_cell_actions, describe_cell_intent
from quartz.tui.banner import _fmt_k, format_usage_metrics
from quartz.tui.banner import _short_path as _short_path
from quartz.tui.palette import active_palette
from quartz.tui.turn_progress import (
    CellGroupBuffer as CellGroupBuffer,
)
from quartz.tui.turn_progress import (
    TurnProgressTracker as TurnProgressTracker,
)

if TYPE_CHECKING:
    from quartz.core.compact import CompactionResult
    from quartz.core.loop import TurnUsage
    from quartz.kernel.client import CellResult

console = Console()

_SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _spinner_frame(elapsed: float, interval: float = 0.08) -> str:
    idx = int(max(0.0, elapsed) / interval) % len(_SPINNER_FRAMES)
    return _SPINNER_FRAMES[idx]

_active_dock: Any | None = None
_active_dock_lock = threading.RLock()

def set_active_dock(dock: Any | None) -> None:
    """Register or clear the active dock instance."""
    global _active_dock
    with _active_dock_lock:
        _active_dock = dock


def get_active_dock() -> Any | None:
    """Return the active dock instance, if any."""
    with _active_dock_lock:
        return _active_dock


class _DockStatus:
    """Context manager routing status updates to the active dock."""

    def __init__(self, dock: Any, status: Any) -> None:
        self._dock = dock
        self._status = status

    def __enter__(self) -> _DockStatus:
        self._dock.set_transient_status(self._status)
        return self

    def __exit__(self, *_: Any) -> None:
        self._dock.set_transient_status(None)

    def update(self, status: Any = None, **_: Any) -> None:
        if status is not None:
            self._status = status
            self._dock.set_transient_status(status)


def console_print(*objects: Any, **kwargs: Any) -> None:
    """Print to the active dock scrollback if running, else `console.print`."""
    dock = get_active_dock()
    if dock is not None:
        dock.emit_renderable(*objects, **kwargs)
        return
    console.print(*objects, **kwargs)


def dock_status(status: Any, **kwargs: Any) -> Any:
    """Return a status context manager routed to the active dock when running."""
    dock = get_active_dock()
    if dock is not None:
        return _DockStatus(dock, status)
    return console.status(status, **kwargs)


def _active_width() -> int:
    dock = get_active_dock()
    if dock is not None:
        return max(20, int(dock.terminal_width))
    return max(20, int(console.width or 80))


class MarkdownBlockStreamer:
    """Buffers streamed text and emits complete Markdown blocks without cursor-up redraws."""

    def __init__(self, emit: Callable[[str], None]) -> None:
        self._emit = emit
        self._tail = ""
        self._block_lines: list[str] = []
        self._in_fence = False

    def feed(self, chunk: str) -> None:
        self._tail += chunk.replace("\r\n", "\n")
        if "\n" not in self._tail:
            return

        last_nl = self._tail.rfind("\n")
        complete = self._tail[: last_nl + 1]
        self._tail = self._tail[last_nl + 1 :]

        for line in complete.splitlines(keepends=True):
            stripped = line.strip()
            if stripped.startswith(("```", "~~~")):
                self._in_fence = not self._in_fence
            self._block_lines.append(line)
            if not self._in_fence and stripped == "":
                block = "".join(self._block_lines).strip()
                self._block_lines.clear()
                if block:
                    self._emit(block)

    def flush(self) -> None:
        block = ("".join(self._block_lines) + self._tail).strip()
        self._block_lines.clear()
        self._tail = ""
        self._in_fence = False
        if block:
            self._emit(block)


def render_markdown_block(target: Console, block: str) -> Text | None:
    """Render one Markdown block to Text with no leading or trailing blank lines."""
    from rich.markdown import Markdown

    width = _active_width() if target is console else target.width
    options = target.options.update(width=width)
    rendered: list[Text] = []
    try:
        lines_iter = target.render_lines(Markdown(block), options, pad=False)
    except Exception:
        lines_iter = target.render_lines(Text(block), options, pad=False)
    for segments in lines_iter:
        line = Text()
        for segment in segments:
            if segment.control:
                continue
            line.append(segment.text, style=segment.style)
        rendered.append(line)

    while rendered and not rendered[0].plain.strip():
        rendered.pop(0)
    while rendered and not rendered[-1].plain.strip():
        rendered.pop()
    if not rendered:
        return None
    return Text("\n").join(rendered)


class BlockPrinter:
    """Print Markdown blocks, cells, and notices separated by exactly one blank line."""

    def __init__(self, target: Console) -> None:
        self._console = target
        self._started = False
        self.before_print: Callable[[], None] | None = None
        self.after_print: Callable[[], None] | None = None

    def reset(self) -> None:
        """Mark the start of a turn so the first block gets no leading blank line."""
        self._started = False

    def _separate(self) -> None:
        if self._started:
            self._console.print()
        self._started = True

    def markdown(self, block: str) -> None:
        text = render_markdown_block(self._console, block)
        if text is None:
            return
        if self.before_print:
            self.before_print()
        dock = get_active_dock() if self._console is console else None
        if dock is not None:
            leading = self._started
            self._started = True
            dock.emit_renderable(text, leading_newline=leading, soft_wrap=True)
        else:
            self._separate()
            self._console.print(text, soft_wrap=True)
        if self.after_print:
            self.after_print()

    def block(self, renderable: Any) -> None:
        if self.before_print:
            self.before_print()
        dock = get_active_dock() if self._console is console else None
        if dock is not None:
            leading = self._started
            self._started = True
            dock.emit_renderable(renderable, leading_newline=leading)
        else:
            self._separate()
            self._console.print(renderable)
        if self.after_print:
            self.after_print()


printer = BlockPrinter(console)


def _active_printer() -> BlockPrinter:
    """The printer new output must go through.

    Read through this (or `render.printer`) rather than importing `printer` by
    name: tests swap the module global to capture output.
    """
    return printer


def _render_prefixed_lines(
    text_or_str: str | Text,
    *,
    prefix: str = "│ ",
    prefix_style: str | Style = "dim",
    text_style: str | Style = "",
    width: int | None = None,
) -> Text:
    """Wrap content lines to fit inside `width` and prepend `prefix` to every wrapped line."""
    target_width = max(20, int(width if width is not None else _active_width()))
    inner_width = max(20, target_width - len(prefix))
    source = text_or_str if isinstance(text_or_str, Text) else Text(text_or_str, style=text_style)

    raw_lines = source.split("\n", allow_blank=True) or [Text("", style=text_style)]
    wrapped_lines: list[Text] = []
    wrap_console = Console(width=inner_width, color_system=None)
    for raw_line in raw_lines:
        parts = raw_line.wrap(wrap_console, inner_width) if raw_line.plain else []
        if not parts:
            parts = [Text("", style=text_style)]
        for part in parts:
            prefixed = Text()
            prefixed.append(prefix, style=prefix_style)
            prefixed.append_text(part)
            wrapped_lines.append(prefixed)

    return Text("\n").join(wrapped_lines)


def render_user_prompt(text: str, *, width: int | None = None) -> Text:
    """Render a committed user prompt with wrap-safe `▌ ` left bar."""
    return _render_prefixed_lines(
        text.rstrip("\n"),
        prefix="▌ ",
        prefix_style="bold",
        text_style="bold",
        width=width,
    )


def _render_gutter_block(
    title: str,
    content: str,
    *,
    title_style: str | Style = "dim",
    bar_style: str | Style = "dim",
    width: int | None = None,
) -> None:
    """Render a borderless wrap-safe left-gutter block (fx-style, no Panel box)."""
    header = Text()
    header.append("│ ", style=bar_style)
    header.append(title, style=title_style)
    body = _render_prefixed_lines(
        content.rstrip("\n"),
        prefix="│ ",
        prefix_style=bar_style,
        width=width,
    )
    out = Text.assemble(header, "\n", body)
    _active_printer().block(out)


def _render_tool_call(code: str) -> None:
    _render_gutter_block("ipython", code)


def _render_tool_result(res: CellResult) -> None:
    text = res.format_for_model()
    title = "out" if res.ok else "error"
    style = "dim" if res.ok else active_palette().error
    _render_gutter_block(title, text, title_style=style, bar_style=style)


def format_compact_cell_summary(
    index: int, code: str, res: CellResult, duration: float
) -> str:
    """Format a 1-line collapsible summary chip for an executed ipython cell."""
    out_text = res.format_for_model().strip()
    out_lines = out_text.splitlines() if out_text and out_text != "(ok, no output)" else []

    intent = describe_cell_intent(code)
    if res.ok:
        out_summary = (
            f"{len(out_lines)} lines out"
            if len(out_lines) > 1
            else (out_lines[0][:50] if out_lines else "no output")
        )
        return f"· #{index} · {intent} · {out_summary} · {duration:.2f}s"
    err_lines = [ln.strip() for ln in (res.stderr or out_text).splitlines() if ln.strip()]
    err_preview = err_lines[-1][:70] if err_lines else "error"
    return f"× #{index} · {intent} · {err_preview} · {duration:.2f}s"


def _render_compaction(result: CompactionResult) -> None:
    from quartz.core.compact import CompactionReason

    saved = max(0, result.estimated_tokens_before - result.estimated_tokens_after)
    if result.reason is CompactionReason.SUMMARIZED:
        label = (
            f"· compact · summarized {result.summarized} older messages"
            f" · kept {result.kept} recent"
        )
    elif result.reason is CompactionReason.CLEARED_TOOL_RESULTS:
        label = f"· compact · cleared {result.cleared} stale tool results"
    else:
        return
    _active_printer().block(Text(f"{label} · ~{_fmt_k(saved)} tokens freed", style="dim"))


def _render_bash_notice(notice: str) -> None:
    _render_gutter_block("notice", notice)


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
        return Group(
            Text(
                format_compact_cell_summary(idx, code, res, duration),
                style="dim" if res.ok else active_palette().error,
            )
        )
    return format_aggregated_cell_summary(entries)


_BUCKET_LABELS: dict[str, tuple[str, str]] = {
    "read": ("Explored", "file"),
    "find": ("Explored", "file"),
    "list_dir": ("Explored", "file"),
    "edit": ("Edited", "file"),
    "run": ("Ran", "command"),
    "mcp": ("Called", "tool"),
}

_BUCKET_NOUNS: dict[str, tuple[str, str]] = {
    "read": ("reads", "read"),
    "find": ("finds", "find"),
    "list_dir": ("finds", "find"),
    "edit": ("edits", "edit"),
    "run": ("commands", "command"),
    "mcp": ("calls", "call"),
}

_MAX_BUCKET_LINES = 8
_MAX_EVIDENCE_PER_BUCKET = 3
_MAX_EVIDENCE_CHARS = 110
_FAILURE_PREVIEW_CHARS = 60


def _bucket_evidence(label: str, bucket: str) -> str:
    """Strip a detail label's verb prefix down to its evidence noun phrase."""
    prefixes = {
        "read": ("Read ",),
        "find": ("Find ", "Search "),
        "list_dir": ("List ",),
        "edit": ("Edit ", "Write "),
        "run": ("Run ",),
        "mcp": ("MCP ", "Calling "),
    }
    for prefix in prefixes.get(bucket, ()):
        if label.startswith(prefix):
            return label[len(prefix):].strip(" \u00b7")
    return label


def _compress_evidence(labels: list[str]) -> list[str]:
    """Collapse runs of identical evidence into ``label xN`` form."""
    compressed: list[str] = []
    for label in labels:
        if compressed and compressed[-1].split(" x")[0] == label and label.lower().startswith(("run ", "ran ")):
            head, _, tail = compressed[-1].rpartition(" x")
            try:
                count = int(tail)
            except ValueError:
                compressed.append(label)
            else:
                compressed[-1] = f"{head} x{count + 1}"
            continue
        compressed.append(label)
    return compressed


def _failure_preview(res: Any) -> str:
    out_text = res.format_for_model().strip()
    err_lines = [ln.strip() for ln in (res.stderr or out_text).splitlines() if ln.strip()]
    return err_lines[-1][:_FAILURE_PREVIEW_CHARS] if err_lines else "error"


def format_aggregated_cell_summary(
    entries: list[tuple[int, str, CellResult, float]],
) -> Group:
    """Aggregate a whole window of cells into verb-bucketed summary lines.

    Entries are grouped by action category (Explored/Edited/Ran/Called) in
    first-seen order. Each bucket shows a count, concrete evidence from
    `describe_cell_intent` details, and any failure previews. Past
    `_MAX_BUCKET_LINES` buckets, the remainder collapses into one elision
    line with per-category counts. A single entry keeps the exact compact
    chip format. Never raises: unclassifiable cells fall back to verbatim
    per-cell lines.
    """
    if not entries:
        return Group()
    if len(entries) == 1:
        idx, code, res, duration = entries[0]
        return Group(
            Text(
                format_compact_cell_summary(idx, code, res, duration),
                style="dim" if res.ok else active_palette().error,
            )
        )

    try:
        return _format_aggregated_entries(entries)
    except Exception:
        lines = [
            Text(f"  {'\u2713' if res.ok else '\u2717'} #{idx} · {describe_cell_actions(code)}", style="dim" if res.ok else active_palette().error)
            for idx, code, res, _dur in entries
        ]
        return Group(*lines)


def _format_aggregated_entries(entries: list[tuple[int, str, CellResult, float]]) -> Group:
    class _Bucket:
        __slots__ = ("count", "evidence", "failures", "labels")

        def __init__(self) -> None:
            self.count = 0
            self.evidence: list[str] = []
            self.failures: list[str] = []
            self.labels: list[str] = []

    buckets: dict[str, _Bucket] = {}
    order: list[str] = []
    per_category: Counter[str] = Counter()
    for _idx, code, res, _dur in entries:
        categories = classify_cell_actions(code) or ["run"]
        primary = categories[0]
        per_category[primary] += len(categories)
        bucket_name = primary
        if bucket_name not in buckets:
            buckets[bucket_name] = _Bucket()
            order.append(bucket_name)
        bucket = buckets[bucket_name]
        bucket.count += 1
        labels = cell_detail_labels(code)
        details = ", ".join(_bucket_evidence(label, bucket_name) for label in labels if label)
        bucket.labels.append(details)
        if not res.ok:
            bucket.failures.append(_failure_preview(res))
        elif details and len(bucket.evidence) < _MAX_EVIDENCE_PER_BUCKET and details not in bucket.evidence:
            bucket.evidence.append(details)

    lines: list[Text] = []
    visible = order[:_MAX_BUCKET_LINES]
    for bucket_name in visible:
        bucket = buckets[bucket_name]
        verb, noun = _BUCKET_LABELS.get(bucket_name, ("Ran", "command"))
        head = f"{verb} {bucket.count} {noun}" + ("s" if bucket.count != 1 else "")
        evidence = _compress_evidence(bucket.evidence)
        parts: list[str] = []
        if evidence:
            joined = " · ".join(evidence)
            if len(joined) > _MAX_EVIDENCE_CHARS:
                joined = joined[:_MAX_EVIDENCE_CHARS].rstrip() + "\u2026"
            parts.append(f"({joined})")
        if bucket.failures:
            # Footer-only failure signaling: a bucket with one failed read
            # among many successes must not paint the whole line red —
            # that reads as an alarm for routine exploratory errors the
            # model routinely absorbs. The count lives in the footer (and
            # per-bucket below, dim); red is never used here.
            parts.append(f"{len(bucket.failures)} failed")
        line = head + (f" {' '.join(parts)}" if parts else "")
        lines.append(Text(f"\u25cf {line}", style="dim"))

    overflow = order[_MAX_BUCKET_LINES:]
    if overflow:
        hidden = sum(buckets[name].count for name in overflow)
        failed_hidden = sum(len(buckets[name].failures) for name in overflow)
        counts = ", ".join(
            f"{per_category[name]} {_BUCKET_NOUNS.get(name, ('actions', 'action'))[0]}"
            for name in overflow
        )
        elision = f"\u2026 {hidden} more actions ({counts}"
        if failed_hidden:
            elision += f": {failed_hidden} failed"
        elision += ") \u2026"
        lines.append(Text(elision, style="dim"))

    total_failed = sum(1 for _i, _c, res, _d in entries if not res.ok)
    total_dur = sum(d for _i, _c, _r, d in entries)
    footer = f"  {len(entries)} cells \u00b7 {total_dur:.2f}s"
    if total_failed:
        footer += f" \u00b7 {total_failed} failed"
    lines.append(Text(footer, style="dim"))
    return Group(*lines)


def render_todo_panel(todos: list[dict[str, str]]) -> list[Text]:
    """Render the pinned task list: `x/y steps` header plus one line per item."""
    from quartz.core.todo import TodoStatus, count_completed

    if not todos:
        return []
    done = count_completed(todos)
    header = Text(f"{done}/{len(todos)} steps", style="dim")
    lines: list[Text] = [header]
    for item in todos:
        text = item.get("text", "")
        status = item.get("status", TodoStatus.PENDING.value)
        if status == TodoStatus.COMPLETED.value:
            lines.append(Text(f"\u2713 {text}", style="dim"))
        elif status == TodoStatus.ACTIVE.value:
            lines.append(Text(f"  \u25cf {item.get('text', '')}", style=active_palette().warning))
        else:
            lines.append(Text(f"  \u25cb {text}", style="dim"))
    return lines





def _fmt_duration(seconds: float) -> str:
    if seconds < 1.0:
        return f"{max(0.0, seconds):.1f}s"
    whole = round(seconds)
    if whole < 60:
        return f"{whole}s"
    mins, secs = divmod(whole, 60)
    return f"{mins}m {secs}s"


def _fmt_thought_duration(seconds: float) -> str:
    """Format elapsed thinking time in whole seconds / minutes (e.g. '1 minute 30 seconds')."""
    whole = round(max(0.0, seconds))
    if whole < 1:
        return "<1 second"
    if whole < 60:
        return f"{whole} {'second' if whole == 1 else 'seconds'}"
    mins, secs = divmod(whole, 60)
    min_part = f"{mins} {'minute' if mins == 1 else 'minutes'}"
    if secs == 0:
        return min_part
    sec_part = f"{secs} {'second' if secs == 1 else 'seconds'}"
    return f"{min_part} {sec_part}"


def _fmt_stopwatch(elapsed: float) -> str:
    """Format live elapsed seconds for the thinking stopwatch spinner."""
    whole = int(max(0.0, elapsed))
    if whole < 60:
        return f"{whole}s"
    mins, secs = divmod(whole, 60)
    return f"{mins}m {secs}s"


def format_tok_per_sec(completion_tokens: int, elapsed_s: float) -> str | None:
    if completion_tokens <= 0 or elapsed_s <= 0:
        return None
    tps = completion_tokens / elapsed_s
    return f"{round(tps)} tok/s" if tps >= 10 else f"{tps:.1f} tok/s"


def _format_turn_timing(
    turn_seconds: float,
    total_seconds: float,
    turn_count: int,
    *,
    completion_tokens: int = 0,
) -> str:
    unit = "turn" if turn_count == 1 else "turns"
    base = f"{_fmt_duration(turn_seconds)} · total {_fmt_duration(total_seconds)} ({turn_count} {unit})"
    if tps := format_tok_per_sec(completion_tokens, turn_seconds):
        return f"{base} · {tps}"
    return base


def _format_turn_footer(usage: TurnUsage, max_context_tokens: int) -> str:
    ctx_value, cache_value = format_usage_metrics(usage, max_context_tokens)
    base = f"ctx {ctx_value} · CH {cache_value}"
    if usage.total_cost_usd > 0:
        return f"{base} · {format_cost_usd(usage.total_cost_usd)}"
    return base
