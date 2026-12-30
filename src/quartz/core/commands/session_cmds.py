"""Session, transcript, compaction, kernel inspection, and lifecycle commands."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import TYPE_CHECKING, Any

from quartz import herdr
from quartz.core.background import running_bash_jobs
from quartz.core.commands.registry import COMMAND_REGISTRY, CommandResult
from quartz.core.loop import TurnUsage
from quartz.core.pricing import format_cost_usd
from quartz.core.scratch import (
    clear_scratch_dir,
    format_scratch_size,
    scratch_stats,
    session_scratch_dir,
)
from quartz.core.session import Session
from quartz.core.session_naming import cancel_pending_auto_name, emit_session_title
from quartz.core.todo import format_todo_progress_line, is_todo_complete, render_todo_lines
from quartz.storage.usage import (
    ModelUsageSummary,
    get_session_usage_by_model,
    get_usage_by_model,
    get_usage_summary,
)

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

logger = logging.getLogger(__name__)

__all__ = ["cmd_compact", "cmd_jobs", "cmd_schedule", "switch_session"]


async def switch_session(rt: AgentRuntime, session_id: str) -> Session:
    """Load *session_id*, swap session lock, rebind kernel scratch/session, and restore usage.

    Because cells are stateless, switching sessions rebinds the session ID and
    scratch directory without restarting the kernel (preserving running
    background bash jobs, crons, and MCP servers).

    If the target session persisted its own provider/model/effort, the runtime
    switches to it (without touching the global default); a session with no
    stored triple -- or one whose provider is no longer available -- keeps the
    current runtime's model untouched.
    """
    old_session = rt.active_session
    sessions_dir = getattr(old_session, "sessions_dir", None)
    new_session, new_messages = Session.load(session_id, sessions_dir=sessions_dir)
    swap_lock = getattr(rt, "swap_session_lock", None)
    if callable(swap_lock):
        swap_lock(new_session)
    if getattr(old_session, "id", None) and old_session.id != new_session.id:
        cancel_pending_auto_name(old_session.id)
    rt.active_session = new_session
    herdr.session_changed(new_session.id)
    emit_session_title(new_session, new_messages)
    rt.messages = new_messages
    rt.cell_history.clear()
    rt.pending_images.clear()
    rt.total_elapsed_s = 0.0
    rt.turn_count = 0
    sync_fn = getattr(rt, "sync_session_scratch", None)
    if callable(sync_fn):
        sync_fn()
    rt.usage_stats = TurnUsage.from_dict(rt.active_session.last_usage)
    if new_session.provider is not None or new_session.model is not None or new_session.effort is not None:
        from quartz.core.commands.model_cmds import apply_model_switch

        ok, msg = apply_model_switch(
            rt,
            new_session.provider or rt.provider_name,
            new_session.model,
            new_session.effort,
        )
        if not ok:
            logger.warning("Could not restore model config of session %s: %s", new_session.id, msg)
    return new_session


@COMMAND_REGISTRY.register(
    "/rename",
    "Name or rename the current session (or /rename clear)",
    usage="<name | clear>",
    immediate=True,
    arg_completions=(("clear", "Remove the custom session name"),),
)
def _cmd_rename(rt: AgentRuntime, arg: str) -> CommandResult | None:
    raw = arg.strip()
    if not raw:
        current = getattr(rt.active_session, "name", None)
        if current:
            return CommandResult.text(f"Current session name: {current}\nUsage: /rename <name> | /rename clear")
        return CommandResult.text("Usage: /rename <name> | /rename clear")
    if raw.lower() == "clear":
        rt.active_session.set_name("")
        emit_session_title(rt.active_session, getattr(rt, "messages", None))
        return CommandResult.text("Session name cleared.")
    cleaned = rt.active_session.set_name(raw)
    if not cleaned:
        return CommandResult.error("Session name cannot be empty.")
    emit_session_title(rt.active_session, getattr(rt, "messages", None))
    return CommandResult.text(f"Session renamed to: {cleaned}")


COMMAND_REGISTRY.register_terminal_only(
    "/continue",
    "Pick and resume a previous session in this directory",
    usage="[id | name]",
)
COMMAND_REGISTRY.register_terminal_only(
    "/attach",
    "Attach an image, audio, video, or PDF file (or /attach clear)",
    usage="[path]",
    immediate=True,
)


@COMMAND_REGISTRY.register(
    "/helpers",
    "List available REPL helper functions (built-in and custom)",
    immediate=True,
)
def _cmd_helpers(rt: AgentRuntime, arg: str) -> CommandResult | None:
    del arg
    from quartz.kernel.helpers import load_helpers

    if rt.kernel is not None:
        data = rt.kernel.list_helpers()
        helpers_list = data.get("helpers", [])
        warnings = data.get("warnings", [])
    else:
        loaded = load_helpers(cwd=rt.cwd)
        helpers_list = [
            {
                "name": h.name,
                "source": h.source,
                "signature": h.signature,
                "doc": h.doc,
                "file_path": h.file_path,
            }
            for h in loaded.infos.values()
        ]
        warnings = loaded.warnings

    # Builtins first, then custom helpers alphabetically: the order is part of the
    # answer, so it is decided here rather than by whichever transport draws it.
    items = [
        {
            "name": h.get("name", ""),
            "source": h.get("source", ""),
            "signature": h.get("signature", ""),
            "doc": h.get("doc", ""),
        }
        for h in sorted(helpers_list, key=lambda x: (x.get("source") != "builtin", x.get("name", "")))
    ]
    body = "\n".join(f"Warning: {w}" for w in warnings)
    return CommandResult.listing(items, body=body)


COMMAND_REGISTRY.register_terminal_only(
    "/session",
    "Show active session ID and file paths",
    immediate=True,
)


COMMAND_REGISTRY.register_terminal_only(
    "/email",
    "Hand off the active session to a new email thread",
    usage="/email [subject]",
    immediate=False,
)


_USAGE_DAYS_RE = re.compile(r"^(\d+)d$")
_USAGE_HELP = "Usage: /usage [7d | 30d | <N>d | all]"


def _cache_hit_pct(input_tokens: int, cached_tokens: int) -> float | None:
    """Return cache hit percentage in [0.0, 100.0], or None when no input/cache tokens."""
    denom = max(input_tokens, cached_tokens)
    if denom <= 0:
        return None
    return min(100.0, max(0.0, cached_tokens / denom * 100.0))


def _format_model_breakdown(rows: list[ModelUsageSummary]) -> list[str]:
    if not rows:
        return []
    labels = [f"{r.provider}/{r.model}" if r.provider else r.model for r in rows]
    costs = [format_cost_usd(r.total_cost_usd) for r in rows]
    label_w = max(len(lbl) for lbl in labels)
    cost_w = max(len(c) for c in costs)
    lines = ["By model:"]
    for row, label, cost in zip(rows, labels, costs, strict=True):
        call_word = "call" if row.event_count == 1 else "calls"
        cache_pct = _cache_hit_pct(row.total_input_tokens, row.total_cache_read_tokens)
        cache_part = f" ({cache_pct:.1f}% cache)" if cache_pct is not None else ""
        lines.append(
            f"  {label:<{label_w}}  {cost:>{cost_w}}  {row.event_count} {call_word}"
            f"  {row.total_input_tokens:,} in / {row.total_output_tokens:,} out{cache_part}"
        )
    return lines


def _format_cost_delta(current_cost: float, prior_cost: float, days: int) -> str:
    diff = current_cost - prior_cost
    if prior_cost > 0.0:
        pct = (diff / prior_cost) * 100.0
        sign = "+" if diff >= 0.0 else "-"
        pct_sign = "+" if pct >= 0.0 else ""
        return f"{sign}{format_cost_usd(abs(diff))} ({pct_sign}{pct:.1f}%) vs prior {days}d ({format_cost_usd(prior_cost)})"
    if current_cost > 0.0:
        return f"+{format_cost_usd(current_cost)} vs prior {days}d ($0.00)"
    return f"$0.00 vs prior {days}d ($0.00)"


def _format_session_usage(rt: AgentRuntime) -> CommandResult:
    stats = rt.usage_stats
    pct = stats.context_pct(rt.max_context_tokens)
    last_cache_pct = _cache_hit_pct(stats.prompt_tokens, stats.cached_tokens)
    last_cache_str = (
        f"{stats.cached_tokens:,} cached ({last_cache_pct:.1f}%)" if last_cache_pct is not None else "0 cached"
    )

    session_id = getattr(rt.active_session, "id", None)
    model_rows: list[ModelUsageSummary] = []
    if session_id:
        try:
            model_rows = get_session_usage_by_model(session_id)
        except Exception:
            logger.debug("Failed to query session usage by model for %s", session_id, exc_info=True)
            model_rows = []

    has_mem = (
        stats.total_prompt_tokens > 0
        or stats.total_completion_tokens > 0
        or stats.total_cached_tokens > 0
        or stats.total_cost_usd > 0.0
    )
    if has_mem or not model_rows:
        total_in = stats.total_prompt_tokens
        total_out = stats.total_completion_tokens
        total_cached = stats.total_cached_tokens
        total_cost = stats.total_cost_usd
    else:
        total_in = sum(r.total_input_tokens for r in model_rows)
        total_out = sum(r.total_output_tokens for r in model_rows)
        total_cached = sum(r.total_cache_read_tokens for r in model_rows)
        total_cost = sum(r.total_cost_usd for r in model_rows)

    total_cache_pct = _cache_hit_pct(total_in, total_cached)
    total_cache_suffix = f" ({total_cache_pct:.1f}% cache hit)" if total_cache_pct is not None else ""

    total_calls = sum(r.event_count for r in model_rows)
    rate_suffix = ""
    turn_count_raw = getattr(rt, "turn_count", 0)
    turn_count = turn_count_raw if isinstance(turn_count_raw, int) and not isinstance(turn_count_raw, bool) else 0
    if total_calls > 0:
        call_word = "call" if total_calls == 1 else "calls"
        rate_suffix = f" ({format_cost_usd(total_cost / total_calls)}/call across {total_calls} {call_word})"
    elif turn_count > 0 and (has_mem or total_cost > 0.0):
        turn_word = "turn" if turn_count == 1 else "turns"
        rate_suffix = f" ({format_cost_usd(total_cost / turn_count)}/turn across {turn_count} {turn_word})"

    overflow_note = ""
    if stats.is_overflowing(rt.max_context_tokens):
        overflow_note = (
            " ⚠ OVERFLOW: last prompt exceeds this model's context window"
            " (stale denominator or window too small — /compact or /model)"
        )

    lines = [
        f"Last context:  {stats.prompt_tokens:,} / {rt.max_context_tokens:,} ({pct:.1f}%)",
        f"Last cache (CH): {last_cache_str}",
        f"Session total: {total_in:,} in / {total_out:,} out / {total_cached:,} cached{total_cache_suffix}",
        f"Session cost:  {format_cost_usd(total_cost)}{rate_suffix}{overflow_note}",
    ]
    if model_rows:
        lines.extend(_format_model_breakdown(model_rows))
    elif has_mem:
        fallback_label = f"{rt.provider_name}/{rt.model}" if rt.provider_name else rt.model
        fallback_cache = f" ({total_cache_pct:.1f}% cache)" if total_cache_pct is not None else ""
        lines.append("By model:")
        lines.append(
            f"  {fallback_label}  {format_cost_usd(total_cost)}  {total_in:,} in / {total_out:,} out{fallback_cache}"
        )
    lines.append("Tip: /usage 7d · /usage 30d · /usage all")
    return CommandResult.text("\n".join(lines))


def _format_historical_usage(days: int | None) -> CommandResult:
    label = "all time" if days is None else f"last {days}d"
    try:
        if days is None:
            summary = get_usage_summary()
            models = get_usage_by_model()
            prior_summary = None
        else:
            now = time.time()
            window_s = days * 86_400.0
            since_ts = now - window_s
            prior_since_ts = since_ts - window_s
            summary = get_usage_summary(since_ts=since_ts)
            prior_summary = get_usage_summary(since_ts=prior_since_ts, until_ts=since_ts)
            models = get_usage_by_model(since_ts=since_ts)
    except Exception as exc:
        return CommandResult.error(f"Failed to query usage history: {exc}")

    if summary.event_count == 0:
        lines = [f"Usage ({label}): no recorded usage events."]
        if days is not None and prior_summary is not None and prior_summary.event_count > 0:
            lines.append(f"Change:        {_format_cost_delta(0.0, prior_summary.total_cost_usd, days)}")
        lines.append("Tip: /usage (session) · /usage 7d · /usage 30d · /usage all")
        return CommandResult.text("\n".join(lines))

    cache_pct = _cache_hit_pct(summary.total_input_tokens, summary.total_cache_read_tokens)
    cache_suffix = f" ({cache_pct:.1f}% cache hit)" if cache_pct is not None else ""
    call_word = "call" if summary.event_count == 1 else "calls"
    avg_cost = format_cost_usd(summary.total_cost_usd / summary.event_count)
    lines = [
        f"Usage ({label}):",
        (
            f"Total tokens:  {summary.total_input_tokens:,} in / {summary.total_output_tokens:,} out / "
            f"{summary.total_cache_read_tokens:,} cached{cache_suffix}"
        ),
        (
            f"Total cost:    {format_cost_usd(summary.total_cost_usd)} "
            f"({avg_cost}/call across {summary.event_count} {call_word})"
        ),
    ]
    if days is not None and prior_summary is not None:
        lines.append(f"Change:        {_format_cost_delta(summary.total_cost_usd, prior_summary.total_cost_usd, days)}")
    lines.extend(_format_model_breakdown(models))
    lines.append("Tip: /usage (session) · /usage 7d · /usage 30d · /usage all")
    return CommandResult.text("\n".join(lines))


@COMMAND_REGISTRY.register(
    "/usage",
    "Show context window usage, cache hit rate, and session/historical cost",
    usage="[7d | 30d | <N>d | all]",
    immediate=True,
    arg_completions=(
        ("7d", "Last 7 days usage & period delta"),
        ("30d", "Last 30 days usage & period delta"),
        ("all", "All-time usage history"),
    ),
)
def _cmd_usage(rt: AgentRuntime, arg: str) -> CommandResult | None:
    raw = arg.strip().lower()
    if not raw:
        return _format_session_usage(rt)
    if raw == "all":
        return _format_historical_usage(None)
    match = _USAGE_DAYS_RE.match(raw)
    if match:
        days = int(match.group(1))
        if days <= 0:
            return CommandResult.error("Window must be at least 1 day.", body=_USAGE_HELP)
        return _format_historical_usage(days)
    return CommandResult.error(f"Unknown usage range {arg.strip()!r}.", body=_USAGE_HELP)


@COMMAND_REGISTRY.register(
    "/compact",
    "Summarize older conversation messages to free context",
    usage="[focus]",
)
async def cmd_compact(rt: AgentRuntime, arg: str) -> CommandResult | None:
    """Compact older conversation messages while preserving the live kernel."""
    result = await rt.compact(focus=arg or None)
    if not result.changed:
        return CommandResult.text("Nothing to compact yet.")
    return CommandResult(
        kind="text",
        body=f"Context is now ~{result.estimated_tokens_after:,} tokens.",
        items=[
            {
                "reason": result.reason.value,
                "summarized": result.summarized,
                "kept": result.kept,
                "cleared": result.cleared,
                "tokens_before": result.estimated_tokens_before,
                "tokens_after": result.estimated_tokens_after,
            }
        ],
    )


@COMMAND_REGISTRY.register(
    "/prompt",
    "Show the assembled system prompt",
    immediate=True,
)
def _cmd_prompt(rt: AgentRuntime, arg: str) -> CommandResult | None:
    del arg
    return CommandResult.text(rt.system_prompt, title="System Prompt")


@COMMAND_REGISTRY.register(
    "/reset",
    "Clear history, start a new session, and restart the kernel",
)
async def _cmd_reset(rt: AgentRuntime, arg: str) -> CommandResult | None:
    del arg
    old_session_id = getattr(rt.active_session, "id", None)
    if isinstance(old_session_id, str) and old_session_id:
        cancel_pending_auto_name(old_session_id)
    rt.messages.clear()
    rt.cell_history.clear()
    rt.pending_images.clear()
    rt.usage_stats = TurnUsage()
    rt.total_elapsed_s = 0.0
    rt.turn_count = 0
    await asyncio.to_thread(rt.kernel.restart)
    new_session = Session.create(
        rt.cwd,
        sessions_dir=rt.active_session.sessions_dir,
        origin=rt.active_session.origin,
        provider=rt.provider_name,
        model=rt.model,
        effort=rt.effort,
    )
    swap_lock = getattr(rt, "swap_session_lock", None)
    if callable(swap_lock):
        swap_lock(new_session)
    rt.active_session = new_session
    herdr.session_changed(rt.active_session.id)
    sync_fn = getattr(rt, "sync_session_scratch", None)
    if callable(sync_fn):
        sync_fn()
    emit_session_title(rt.active_session, rt.messages)
    return CommandResult.text("Conversation cleared, kernel restarted.")


@COMMAND_REGISTRY.register(
    "/scratch",
    "Show or clear the active session's scratch folder (/scratch clear)",
    usage="[clear]",
    immediate=True,
    arg_completions=(("clear", "Delete files in the session scratch folder"),),
)
def _cmd_scratch(rt: AgentRuntime, arg: str) -> CommandResult | None:
    raw = arg.strip().lower()
    sdir = getattr(rt, "scratch_dir", None)
    if sdir is None:
        session = getattr(rt, "active_session", None)
        session_id = getattr(session, "id", None)
        if not isinstance(session_id, str) or not session_id.strip():
            return CommandResult.error("No active session.")
        sdir = session_scratch_dir(session_id, create=False)
    if raw == "clear":
        removed = clear_scratch_dir(sdir)
        if removed == 0:
            return CommandResult.text(f"Scratch folder is already empty: {sdir}")
        noun = "entry" if removed == 1 else "entries"
        return CommandResult.text(f"Cleared {removed} {noun} from {sdir}.")
    if raw:
        return CommandResult.error("Usage: /scratch | /scratch clear")
    file_count, total_bytes = scratch_stats(sdir)
    noun = "file" if file_count == 1 else "files"
    status = f"{file_count} {noun}, {format_scratch_size(total_bytes)}"
    if not sdir.exists():
        status += " (created on first use)"
    return CommandResult.text(f"Scratch: {sdir}\nContents: {status}")


@COMMAND_REGISTRY.register(
    "/jobs",
    "List, tail, or kill background jobs (/jobs [tail <pid> [lines] | kill <pid>])",
    usage="[tail <pid> [lines] | kill <pid>]",
    immediate=True,
    arg_completions=(
        ("tail", "Show recent output lines of a background job"),
        ("kill", "Terminate a running background job or cron"),
    ),
)
def cmd_jobs(rt: AgentRuntime, arg: str) -> CommandResult | None:
    """List, inspect, or kill running background bash and cron jobs from the active kernel."""
    parts = arg.strip().split()
    if parts:
        sub = parts[0].lower()
        if sub == "tail" and len(parts) >= 2:
            raw_pid = parts[1]
            pid: int | str = int(raw_pid) if raw_pid.isdigit() else raw_pid
            lines = 50
            if len(parts) >= 3:
                try:
                    lines = max(1, min(500, int(parts[2])))
                except ValueError:
                    return CommandResult.error(f"Invalid line count: {parts[2]!r}")
            tail_fn = getattr(rt.kernel, "bash_tail", None)
            if not callable(tail_fn):
                return CommandResult.error("Kernel does not support job tailing.")
            text = tail_fn(pid, lines)
            return CommandResult.text(str(text) if text else f"(no output yet for job {raw_pid})")
        if sub == "kill" and len(parts) == 2:
            raw_pid = parts[1]
            pid = int(raw_pid) if raw_pid.isdigit() else raw_pid
            kill_fn = getattr(rt.kernel, "kill_bash", None)
            if not callable(kill_fn):
                return CommandResult.error("Kernel does not support killing jobs.")
            res = kill_fn(pid)
            if isinstance(res, dict) and res.get("ok") is False:
                return CommandResult.error(str(res.get("error") or f"Could not kill job {raw_pid}"))
            return CommandResult.text(f"Stopped job {raw_pid}.")
        return CommandResult.error("Usage: /jobs | /jobs tail <pid> [lines] | /jobs kill <pid>")

    jobs = running_bash_jobs(rt)
    if not jobs:
        return CommandResult.text("No background jobs running.")
    items: list[dict[str, Any]] = []
    for job in jobs:
        item: dict[str, Any] = {
            "pid": job.get("pid", "?"),
            "command": str(job.get("command", "")),
            "elapsed_s": float(job.get("elapsed_s", 0.0) or 0.0),
            "kind": str(job.get("kind") or "bash"),
        }
        if job.get("schedule") is not None:
            item["schedule"] = job.get("schedule")
        if job.get("description") is not None:
            item["description"] = job.get("description")
        if job.get("next_run") is not None:
            item["next_run"] = job.get("next_run")
        if job.get("runs") is not None:
            item["runs"] = job.get("runs")
        items.append(item)
    return CommandResult.listing(items)


@COMMAND_REGISTRY.register(
    "/schedule",
    "List, add, or cancel scheduled prompts (/schedule [<schedule> <prompt> | cancel <id|all>])",
    usage="[<schedule> <prompt> | cancel <id|all>]",
    aliases=["/cron"],
    immediate=True,
)
def cmd_schedule(rt: AgentRuntime, arg: str) -> CommandResult | None:
    """Manage session-scoped scheduled prompts directly from the slash command bar."""
    raw = arg.strip()
    list_fn = getattr(rt.kernel, "list_crons", None)
    add_fn = getattr(rt.kernel, "add_cron", None)
    cancel_fn = getattr(rt.kernel, "cancel_cron", None)
    cancel_all_fn = getattr(rt.kernel, "cancel_all_crons", None)

    if not raw:
        jobs = list(list_fn()) if callable(list_fn) else []
        if not jobs:
            return CommandResult.text("No active schedules.")
        items = [
            {
                "id": str(j.get("id") or j.get("pid", "?")),
                "schedule": str(j.get("schedule", "")),
                "description": str(j.get("description", "")),
                "prompt": str(j.get("prompt") or j.get("command", "")),
                "runs": int(j.get("runs", 0) or 0),
                "max_runs": j.get("max_runs"),
                "next_run": str(j.get("next_run", "")),
            }
            for j in jobs
        ]
        return CommandResult.listing(items)

    parts = raw.split(maxsplit=1)
    sub = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub == "clear" or (sub in ("cancel", "stop", "rm", "remove") and rest.lower() == "all"):
        if not callable(cancel_all_fn):
            return CommandResult.error("Scheduler is not available on this kernel.")
        count = int(cancel_all_fn())
        if count == 0:
            return CommandResult.text("No active schedules to cancel.")
        return CommandResult.text(f"Cancelled {count} schedule{'s' if count != 1 else ''}.")

    if sub in ("cancel", "stop", "rm", "remove"):
        if not rest:
            return CommandResult.error("Usage: /schedule cancel <id | all>")
        if not callable(cancel_fn):
            return CommandResult.error("Scheduler is not available on this kernel.")
        if cancel_fn(rest):
            return CommandResult.text(f"Cancelled schedule {rest}.")
        return CommandResult.error(f"No active schedule with id {rest!r}.")

    if not callable(add_fn):
        return CommandResult.error("Scheduler is not available on this kernel.")

    from quartz.kernel.cron import parse_cron_command_arg

    try:
        schedule, prompt = parse_cron_command_arg(raw)
        job = add_fn(schedule, prompt)
    except ValueError as exc:
        return CommandResult.error(
            str(exc),
            body=(
                "Examples: /schedule */10 * * * * Check progress | "
                "/schedule 10m Check progress | /schedule in 5m Remind me | /schedule cancel cron-1"
            ),
        )
    desc = str(job.get("description") or schedule)
    job_id = str(job.get("id") or job.get("pid", "?"))
    return CommandResult.text(f"Scheduled {job_id} ({desc}): {prompt}")


@COMMAND_REGISTRY.register(
    "/todo",
    "Show or clear the active task checklist (/todo clear)",
    usage="[clear]",
    immediate=True,
    arg_completions=(("clear", "Clear the active task checklist"),),
)
def _cmd_todo(rt: AgentRuntime, arg: str) -> CommandResult | None:
    raw = arg.strip().lower()
    if raw == "clear":
        if hasattr(rt.active_session, "set_todos"):
            rt.active_session.set_todos([])
        return CommandResult.text("Todo list cleared.")
    if raw:
        return CommandResult.error("Usage: /todo | /todo clear")
    todos = list(getattr(rt.active_session, "todos", None) or ())
    if not todos or is_todo_complete(todos):
        return CommandResult.text("No active todo list.")
    header = format_todo_progress_line(todos)
    return CommandResult.text(f"{header}\n" + "\n".join(render_todo_lines(todos)))


@COMMAND_REGISTRY.register(
    "/help",
    "Show available slash commands",
    immediate=True,
)
def _cmd_help(rt: AgentRuntime, arg: str) -> CommandResult | None:
    del arg
    return CommandResult.text(COMMAND_REGISTRY.format_help())


@COMMAND_REGISTRY.register(
    "/exit",
    "Exit the agent",
    aliases=["/quit"],
    exits=True,
)
def _cmd_exit(rt: AgentRuntime, arg: str) -> CommandResult | None:
    del rt, arg
    return None
