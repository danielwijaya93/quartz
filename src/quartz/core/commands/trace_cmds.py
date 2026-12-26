"""Out-of-band IPython cell execution trace inspection (`/trace`)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from quartz.core.commands.registry import COMMAND_REGISTRY, CommandResult
from quartz.core.trace import CellTraceEntry, read_cell_traces, truncate_preview

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

__all__ = ["cmd_trace"]

_DEFAULT_LIMIT = 15
_MAX_LIMIT = 500
_DEFAULT_SLOW_MS = 1000.0
_LINE_PREVIEW_CHARS = 96


def _parse_trace_args(raw: str) -> tuple[int, bool, float | None, bool, str | None]:
    """Parse `/trace` arguments into ``(limit, errors_only, slow_ms, all_sessions, error_msg)``."""
    tokens = raw.strip().split()
    limit = _DEFAULT_LIMIT
    errors_only = False
    slow_ms: float | None = None
    all_sessions = False

    idx = 0
    while idx < len(tokens):
        tok = tokens[idx].lower()
        if tok == "all":
            all_sessions = True
            idx += 1
        elif tok in ("errors", "error", "err"):
            errors_only = True
            idx += 1
        elif tok == "slow":
            slow_ms = _DEFAULT_SLOW_MS
            idx += 1
            if idx < len(tokens):
                next_tok = tokens[idx]
                try:
                    parsed_ms = float(next_tok)
                except ValueError:
                    continue
                if parsed_ms < 0:
                    return limit, errors_only, slow_ms, all_sessions, "Threshold for `/trace slow <ms>` must be >= 0."
                slow_ms = parsed_ms
                idx += 1
        elif tok.isdigit():
            parsed_limit = int(tok)
            if parsed_limit <= 0:
                return limit, errors_only, slow_ms, all_sessions, "Count for `/trace <N>` must be a positive integer."
            limit = min(parsed_limit, _MAX_LIMIT)
            idx += 1
        else:
            return (
                limit,
                errors_only,
                slow_ms,
                all_sessions,
                f"Unknown /trace argument: {tokens[idx]!r}",
            )
    return limit, errors_only, slow_ms, all_sessions, None


def _format_duration(duration_ms: float) -> str:
    if duration_ms < 10.0:
        return f"{duration_ms:5.1f}ms"
    return f"{duration_ms:5.0f}ms"


def _format_entry_line(entry: CellTraceEntry) -> str:
    ts_str = time.strftime("%H:%M:%S", time.localtime(entry.ts))
    status = "ok " if entry.ok else "ERR"
    dur = _format_duration(entry.duration_ms)
    helpers = ",".join(entry.helpers) if entry.helpers else "-"

    if not entry.ok:
        detail = entry.stderr_preview or entry.stdout_preview
        if entry.error_type and detail:
            if detail.startswith(f"{entry.error_type}:") or detail == entry.error_type:
                preview = detail
            else:
                preview = f"{entry.error_type}: {detail}"
        else:
            preview = entry.error_type or detail or "(error)"
    else:
        preview = entry.stdout_preview or entry.stderr_preview

    preview = truncate_preview(preview, max_chars=_LINE_PREVIEW_CHARS)
    base = f"{ts_str}  {status}  {dur}  [{helpers}]"
    return f"{base}  {preview}" if preview else base


@COMMAND_REGISTRY.register(
    "/trace",
    "Inspect recent IPython cell execution traces",
    usage="[N | errors | slow [ms] | all]",
    immediate=True,
    arg_completions=(
        ("errors", "Show failed cells only"),
        ("slow", "Show slow cells (>=1000ms)"),
        ("all", "Include traces across all sessions"),
        ("10", "Show last 10 cells"),
        ("30", "Show last 30 cells"),
    ),
)
def cmd_trace(rt: AgentRuntime, arg: str) -> CommandResult:
    """Display recent out-of-band cell execution traces."""
    limit, errors_only, slow_ms, all_sessions, parse_err = _parse_trace_args(arg)
    if parse_err is not None:
        return CommandResult.error(parse_err, body="Usage: /trace [N | errors | slow [ms] | all]")

    raw_sid = getattr(getattr(rt, "active_session", None), "id", None)
    current_sid = raw_sid if isinstance(raw_sid, str) and raw_sid else None
    target_sid = None if all_sessions else current_sid
    fell_back_global = False

    entries = read_cell_traces(
        limit=limit,
        session_id=target_sid,
        errors_only=errors_only,
        slow_ms=slow_ms,
    )
    if not entries and target_sid is not None:
        has_session_entries = bool(read_cell_traces(limit=1, session_id=target_sid))
        if not has_session_entries:
            entries = read_cell_traces(
                limit=limit,
                session_id=None,
                errors_only=errors_only,
                slow_ms=slow_ms,
            )
            fell_back_global = True

    scope_parts: list[str] = []
    if all_sessions:
        scope_parts.append("all sessions")
    elif fell_back_global:
        scope_parts.append("global; none in current session")
    elif current_sid:
        scope_parts.append(f"session {current_sid[:8]}")
    else:
        scope_parts.append("all sessions")

    if errors_only:
        scope_parts.append("errors")
    if slow_ms is not None:
        ms_label = f"{slow_ms:.0f}ms" if slow_ms == int(slow_ms) else f"{slow_ms:.1f}ms"
        scope_parts.append(f">={ms_label}")

    title = f"Cell Trace ({', '.join(scope_parts)})"
    tip = "Tip: /trace errors · /trace slow · /trace all · /trace <N>"
    if not entries:
        return CommandResult.text(f"No matching cell traces recorded.\n{tip}", title=title)

    lines = [_format_entry_line(entry) for entry in entries]
    lines.append(tip)
    return CommandResult.text("\n".join(lines), title=title)


@COMMAND_REGISTRY.register(
    "/verbose",
    "Toggle verbose cell code/output panels without restarting (/verbose [on|off])",
    usage="[on | off]",
    immediate=True,
    arg_completions=(
        ("on", "Show full ipython code and output panels"),
        ("off", "Return to compact turn summaries"),
    ),
)
def cmd_verbose(rt: AgentRuntime, arg: str) -> CommandResult:
    """Toggle or set `rt.verbose` at runtime."""
    raw = arg.strip().lower()
    if raw in ("on", "true", "1"):
        rt.verbose = True
    elif raw in ("off", "false", "0"):
        rt.verbose = False
    elif not raw:
        rt.verbose = not bool(rt.verbose)
    else:
        return CommandResult.error("Usage: /verbose [on | off]")
    state = "on (full cell panels)" if rt.verbose else "off (compact summaries)"
    return CommandResult.text(f"Verbose output is now {state}. Tip: press Ctrl+O anytime to inspect recent cells.")


@COMMAND_REGISTRY.register(
    "/diff",
    "Show git diff for the current workspace (/diff [--staged | <path>])",
    usage="[--staged | <path>]",
    immediate=True,
    arg_completions=(("--staged", "Show staged changes"), ("--stat", "Show diffstat summary only")),
)
def cmd_diff(rt: AgentRuntime, arg: str) -> CommandResult:
    """Inspect uncommitted git changes right inside the TUI."""
    import shlex
    import subprocess

    extra = shlex.split(arg.strip()) if arg.strip() else []
    cmd = ["git", "diff", "--no-color", *extra]
    try:
        proc = subprocess.run(cmd, cwd=rt.cwd, capture_output=True, text=True, timeout=5.0, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return CommandResult.error(f"git diff failed: {exc}")
    if proc.returncode != 0:
        err = proc.stderr.strip() or f"git diff exited with status {proc.returncode}"
        return CommandResult.error(err)
    out = proc.stdout.strip()
    if not out:
        return CommandResult.text("Working tree has no matching diff.", title="Git Diff")
    max_chars = 16_000
    if len(out) > max_chars:
        out = f"{out[:max_chars]}\n... [truncated at {max_chars:,} chars; run /diff --stat or /diff <path>]"
    return CommandResult.text(out, title="Git Diff")
