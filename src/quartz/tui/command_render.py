"""Rich terminal renderers for slash-command ``CommandResult`` objects."""

from __future__ import annotations

from collections.abc import Callable

from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from quartz.core.commands import CommandResult
from quartz.core.compact import CompactionReason, CompactionResult
from quartz.core.runtime import AgentRuntime
from quartz.tui.palette import active_palette
from quartz.tui.render import _active_printer, _render_compaction, console_print


def _print(*args: object, **kwargs: object) -> None:
    console_print(*args, **kwargs)

__all__ = [
    "_RENDERERS",
    "_render_compact",
    "_render_help",
    "_render_helpers",
    "_render_jobs",
    "_render_mcp",
    "_render_reset",
    "_render_schedule",
    "_render_settings",
    "render_command_result",
]


def render_command_result(result: CommandResult) -> None:
    """Draw a `CommandResult` as the terminal draws it."""
    if result.kind == "text":
        if result.title:
            _print(Panel(Text(result.body), title=result.title, border_style="dim"))
        else:
            _print(result.body)
        return

    if result.kind == "list":
        if result.body:
            _print(result.body)
        for item in result.items:
            _print(" · ".join(f"{key}: {value}" for key, value in item.items()))
        return

    if result.kind == "error":
        message = f"[red]{escape(result.message)}[/red]"
        if result.body:
            message = f"{message}\n[dim]{escape(result.body)}[/dim]"
        _print(message)
        return

    _print(f"[dim]{escape(result.message)}[/dim]")


def _render_helpers(rt: AgentRuntime, result: CommandResult) -> None:
    del rt
    table = Table(title="REPL Helper Functions", show_header=True, header_style="bold magenta")
    table.add_column("Name", style="cyan", no_wrap=True)
    table.add_column("Source", style="green")
    table.add_column("Signature", style="dim")
    table.add_column("Description", style="white")
    for h in result.items:
        table.add_row(
            str(h.get("name", "")),
            str(h.get("source", "")),
            str(h.get("signature", "")),
            str(h.get("doc", "")),
        )
    _active_printer().block(table)
    for line in result.body.splitlines():
        if line.strip():
            _active_printer().block(Text(line, style=active_palette().warning))


def _render_jobs(rt: AgentRuntime, result: CommandResult) -> None:
    del rt
    if not result.items:
        _active_printer().block(Text(result.body, style="dim"))
        return
    from quartz.core.background import format_job_check_every, job_kind_tag
    from quartz.core.cell_summary import describe_job_label
    from quartz.tui.render import _fmt_stopwatch

    table = Table(show_header=True)
    table.add_column("KIND")
    table.add_column("PID")
    table.add_column("JOB")
    table.add_column("ELAPSED")
    table.add_column("EVERY")
    for job in result.items:
        command = str(job.get("command", ""))
        elapsed_s = float(job.get("elapsed_s", 0.0) or 0.0)
        kind_raw = str(job.get("kind") or "bash")
        if kind_raw == "cron":
            desc = str(job.get("description") or job.get("schedule") or "cron")
            check_every = str(job.get("schedule") or desc)
            kind_style = "yellow"
            job_cell = Text(desc)
            if command:
                job_cell.append("\n")
                job_cell.append(command, style="dim")
        else:
            label = describe_job_label(command)
            check_every = format_job_check_every(job) or "\u2014"
            kind_style = (
                "green" if kind_raw == "bash-detached" else "magenta" if kind_raw == "subagent" else "cyan"
            )
            job_cell = Text(label)
            if command:
                job_cell.append("\n")
                job_cell.append(command, style="dim")
        table.add_row(
            Text(job_kind_tag(job.get("kind")), style=kind_style),
            str(job.get("pid", "?")),
            job_cell,
            _fmt_stopwatch(elapsed_s),
            check_every,
        )
    _active_printer().block(table)


def _render_schedule(rt: AgentRuntime, result: CommandResult) -> None:
    del rt
    if result.kind != "list":
        render_command_result(result)
        return
    table = Table(show_header=True)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("SCHEDULE", style="yellow")
    table.add_column("PROMPT")
    table.add_column("RUNS", justify="right")
    table.add_column("NEXT RUN", style="dim")
    for item in result.items:
        runs = item.get("runs", 0)
        max_runs = item.get("max_runs")
        runs_str = f"{runs}/{max_runs}" if max_runs is not None else str(runs)
        sched = str(item.get("description") or item.get("schedule") or "")
        raw_sched = str(item.get("schedule") or "")
        sched_cell = Text(sched)
        if raw_sched and raw_sched != sched:
            sched_cell.append(f"\n{raw_sched}", style="dim")
        table.add_row(
            str(item.get("id", "?")),
            sched_cell,
            str(item.get("prompt", "")),
            runs_str,
            str(item.get("next_run", "") or "\u2014"),
        )
    _active_printer().block(table)


def _render_compact(rt: AgentRuntime, result: CommandResult) -> None:
    del rt
    if result.items:
        data = result.items[0]
        _render_compaction(
            CompactionResult(
                messages=[],
                summarized=int(data["summarized"]),
                kept=int(data["kept"]),
                cleared=int(data["cleared"]),
                reason=CompactionReason(str(data["reason"])),
                estimated_tokens_before=int(data["tokens_before"]),
                estimated_tokens_after=int(data["tokens_after"]),
            )
        )
    _print(f"[dim]{escape(result.body)}[/dim]")


def _render_settings(rt: AgentRuntime, result: CommandResult) -> None:
    del rt
    if result.kind == "error" or result.title:
        render_command_result(result)
        return
    _print(f"[green]{escape(result.body)}[/green]")


def _render_reset(rt: AgentRuntime, result: CommandResult) -> None:
    del rt
    _active_printer().block(Text(result.body, style=active_palette().warning))


def _render_help(rt: AgentRuntime, result: CommandResult) -> None:
    del rt
    _active_printer().block(Text(result.body))


def _render_mcp(rt: AgentRuntime, result: CommandResult) -> None:
    if result.kind == "list":
        for item in result.items:
            label = escape(str(item.get("label", "")))
            detail = escape(str(item.get("detail", "")))
            _print(f"  [cyan]{label}[/cyan] — {detail}")
        return
    _render_settings(rt, result)


_RENDERERS: dict[str, Callable[[AgentRuntime, CommandResult], None]] = {
    "/helpers": _render_helpers,
    "/jobs": _render_jobs,
    "/schedule": _render_schedule,
    "/compact": _render_compact,
    "/settings": _render_settings,
    "/reset": _render_reset,
    "/help": _render_help,
    "/mcp": _render_mcp,
}
