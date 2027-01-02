"""Terminal rendering, Markdown streaming, cell summaries, and turn progress."""

from __future__ import annotations

import contextlib
import threading
import time as time
from collections.abc import Callable, Generator
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from rich.console import Console
from rich.style import Style
from rich.text import Text

from quartz.tui.banner import _fmt_k
from quartz.tui.banner import _short_path as _short_path
from quartz.tui.palette import active_palette, rich_theme
from quartz.tui.summary_render import (
    format_aggregated_cell_summary as format_aggregated_cell_summary,
)
from quartz.tui.summary_render import (
    format_compact_cell_summary as format_compact_cell_summary,
)
from quartz.tui.summary_render import (
    format_grouped_cell_summary as format_grouped_cell_summary,
)
from quartz.tui.summary_render import (
    render_todo_panel as render_todo_panel,
)
from quartz.tui.turn_progress import (
    CellGroupBuffer as CellGroupBuffer,
)
from quartz.tui.turn_progress import (
    TurnProgressTracker as TurnProgressTracker,
)

if TYPE_CHECKING:
    from quartz.core.compact import CompactionResult
    from quartz.core.events import CellResult

console = Console()

_SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _spinner_frame(elapsed: float, interval: float = 0.08) -> str:
    idx = int(max(0.0, elapsed) / interval) % len(_SPINNER_FRAMES)
    return _SPINNER_FRAMES[idx]


_active_dock: Any | None = None
_active_dock_lock = threading.RLock()
_command_output_sink: ContextVar[list[Any] | None] = ContextVar("quartz_command_output_sink", default=None)


@contextlib.contextmanager
def capture_command_output() -> Generator[list[Any]]:
    """Capture ``console_print`` / ``BlockPrinter`` output in the current async task."""
    sink: list[Any] = []
    token = _command_output_sink.set(sink)
    try:
        yield sink
    finally:
        _command_output_sink.reset(token)


@contextlib.contextmanager
def bypass_command_output_capture() -> Generator[None]:
    """Temporarily route output straight to scrollback while a command capture is active."""
    token = _command_output_sink.set(None)
    try:
        yield
    finally:
        _command_output_sink.reset(token)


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
    """Print to the active command output sink, dock scrollback, or `console.print`."""
    sink = _command_output_sink.get()
    if sink is not None:
        if not objects:
            sink.append(Text(""))
        elif len(objects) == 1:
            sink.append(objects[0])
        else:
            sep = str(kwargs.get("sep", " "))
            sink.append(sep.join(str(obj) for obj in objects))
        return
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
        self._tail_chunks: list[str] = []
        self._block_lines: list[str] = []
        self._last_content_len: int = 0
        self._fence: tuple[str, int] | None = None

    @staticmethod
    def _fence_marker(stripped: str) -> tuple[str, int, str] | None:
        if not stripped or stripped[0] not in ("`", "~"):
            return None
        ch = stripped[0]
        count = len(stripped) - len(stripped.lstrip(ch))
        if count < 3:
            return None
        return ch, count, stripped[count:]

    def feed(self, chunk: str) -> None:
        normalized = chunk.replace("\r\n", "\n")
        self._tail_chunks.append(normalized)
        if "\n" not in normalized:
            return

        tail = "".join(self._tail_chunks)
        last_nl = tail.rfind("\n")
        complete = tail[: last_nl + 1]
        remainder = tail[last_nl + 1 :]
        self._tail_chunks = [remainder] if remainder else []

        for line in complete.splitlines(keepends=True):
            stripped = line.strip()
            marker = self._fence_marker(stripped)
            if marker is not None:
                ch, count, rest = marker
                if self._fence is None:
                    # CommonMark: backtick fence info strings cannot contain backticks.
                    if ch != "`" or "`" not in rest:
                        self._fence = (ch, count)
                elif ch == self._fence[0] and count >= self._fence[1] and rest == "":
                    self._fence = None
            self._block_lines.append(line)
            if stripped:
                self._last_content_len = len(self._block_lines)
            if self._fence is None and stripped == "":
                block = "".join(self._block_lines).strip()
                self._block_lines.clear()
                self._last_content_len = 0
                if block:
                    self._emit(block)

    def preview_tail(self, max_lines: int = 12) -> list[str]:
        """Return the last ``max_lines`` lines of buffered Markdown text in O(max_lines)."""
        if max_lines <= 0 or (not self._block_lines and not self._tail_chunks):
            return []
        partial = "".join(self._tail_chunks) if self._tail_chunks else ""
        partial_r = partial.rstrip()
        if partial_r:
            if "\r" in partial_r or "\x0b" in partial_r or "\x0c" in partial_r:
                tail_parts = partial_r.splitlines()
            else:
                tail_parts = [partial_r]
            if len(tail_parts) >= max_lines:
                return tail_parts[-max_lines:]
            need = max_lines - len(tail_parts)
            start = max(0, len(self._block_lines) - need)
            head = [ln[:-1] if ln.endswith("\n") else ln for ln in self._block_lines[start:]]
            head.extend(tail_parts)
            return head
        end = self._last_content_len
        if end <= 0:
            return []
        start = max(0, end - max_lines)
        head = [ln[:-1] if ln.endswith("\n") else ln for ln in self._block_lines[start:end]]
        head[-1] = head[-1].rstrip()
        return head

    def preview(self) -> str:
        """Return the currently buffered (not yet emitted) Markdown text."""
        if not self._block_lines and not self._tail_chunks:
            return ""
        if not self._block_lines:
            return "".join(self._tail_chunks).rstrip()
        if not self._tail_chunks:
            return "".join(self._block_lines[: self._last_content_len]).rstrip()
        return ("".join(self._block_lines) + "".join(self._tail_chunks)).rstrip()

    def flush(self) -> None:
        block = ("".join(self._block_lines) + "".join(self._tail_chunks)).strip()
        self._block_lines.clear()
        self._last_content_len = 0
        self._tail_chunks.clear()
        self._fence = None
        if block:
            self._emit(block)


def render_markdown_block(target: Console, block: str) -> Text | None:
    """Render one Markdown block to Text with no leading or trailing blank lines."""
    from rich.markdown import Markdown

    width = _active_width() if target is console else target.width
    options = target.options.update(width=width)
    rendered: list[Text] = []

    def _collect(lines_iter: Any) -> None:
        for segments in lines_iter:
            line = Text()
            for segment in segments:
                if segment.control:
                    continue
                line.append(segment.text, style=segment.style)
            rendered.append(line)

    # Resolve Markdown styles (notably ``markdown.code``) against the active
    # palette here, at first render: the returned Text carries those styles
    # into scrollback, where a later console's theme cannot restyle them.
    with target.use_theme(rich_theme(active_palette())):
        try:
            _collect(target.render_lines(Markdown(block), options, pad=False))
        except Exception:
            rendered.clear()
            _collect(target.render_lines(Text(block), options, pad=False))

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
        if self._console is console and (sink := _command_output_sink.get()) is not None:
            sink.append(text)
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
        if self._console is console and (sink := _command_output_sink.get()) is not None:
            sink.append(renderable)
            return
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


_WRAP_CONSOLE_LOCK = threading.Lock()
_WRAP_CONSOLE_CACHE: tuple[int, Console] | None = None


def _get_wrap_console(inner_width: int) -> Console:
    global _WRAP_CONSOLE_CACHE
    with _WRAP_CONSOLE_LOCK:
        if _WRAP_CONSOLE_CACHE is None or _WRAP_CONSOLE_CACHE[0] != inner_width:
            _WRAP_CONSOLE_CACHE = (inner_width, Console(width=inner_width, color_system=None))
        return _WRAP_CONSOLE_CACHE[1]


def _render_prefixed_lines(
    text_or_str: str | Text,
    *,
    prefix: str = "│ ",
    continuation_prefix: str | None = None,
    prefix_style: str | Style = "dim",
    text_style: str | Style = "",
    width: int | None = None,
) -> Text:
    """Wrap content lines and prefix the first and continuation lines as requested."""
    target_width = max(20, int(width if width is not None else _active_width()))
    inner_width = max(20, target_width - len(prefix))
    source = text_or_str if isinstance(text_or_str, Text) else Text(text_or_str, style=text_style)

    raw_lines = source.split("\n", allow_blank=True) or [Text("", style=text_style)]
    wrapped_lines: list[Text] = []
    wrap_console = _get_wrap_console(inner_width)
    for raw_line in raw_lines:
        parts = raw_line.wrap(wrap_console, inner_width) if raw_line.plain else []
        if not parts:
            parts = [Text("", style=text_style)]
        for part in parts:
            prefixed = Text()
            line_prefix = prefix if not wrapped_lines or continuation_prefix is None else continuation_prefix
            prefixed.append(line_prefix, style=prefix_style)
            prefixed.append_text(part)
            wrapped_lines.append(prefixed)

    return Text("\n").join(wrapped_lines)


def render_user_prompt(text: str, *, width: int | None = None) -> Text:
    """Render a committed user prompt with a marker on the first line only."""
    accent = active_palette().accent
    return _render_prefixed_lines(
        text.rstrip("\n"),
        prefix="❯ ",
        continuation_prefix="  ",
        prefix_style=accent,
        text_style=accent,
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


def _render_compaction(result: CompactionResult) -> None:
    from quartz.core.compact import CompactionReason

    saved = max(0, result.estimated_tokens_before - result.estimated_tokens_after)
    if result.reason is CompactionReason.SUMMARIZED:
        label = f"· compact · summarized {result.summarized} older messages · kept {result.kept} recent"
    elif result.reason is CompactionReason.CLEARED_TOOL_RESULTS:
        label = f"· compact · cleared {result.cleared} stale tool results"
    else:
        return
    _active_printer().block(Text(f"{label} · ~{_fmt_k(saved)} tokens freed", style="dim"))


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
