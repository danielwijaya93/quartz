"""Session, transcript, compaction, kernel inspection, and lifecycle commands."""

from __future__ import annotations

import asyncio
import logging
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
from quartz.core.session_naming import emit_session_title
from quartz.core.todo import format_todo_progress_line, is_todo_complete, render_todo_lines

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

logger = logging.getLogger(__name__)

__all__ = ["cmd_compact", "cmd_jobs", "cmd_schedule", "switch_session"]


async def switch_session(rt: AgentRuntime, session_id: str) -> Session:
    """Load *session_id*, reset runtime counters, restart the kernel, and restore usage.

    If the target session persisted its own provider/model/effort, the runtime
    switches to it (without touching the global default); a session with no
    stored triple -- or one whose provider is no longer available -- keeps the
    current runtime's model untouched.
    """
    new_session, new_messages = Session.load(session_id)
    rt.active_session = new_session
    herdr.session_changed(new_session.id)
    emit_session_title(new_session, new_messages)
    rt.messages = new_messages
    rt.cell_history.clear()
    rt.total_elapsed_s = 0.0
    rt.turn_count = 0
    await asyncio.to_thread(rt.kernel.restart)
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
)
def _cmd_rename(rt: AgentRuntime, arg: str) -> CommandResult | None:
    raw = arg.strip()
    if not raw:
        current = getattr(rt.active_session, "name", None)
        if current:
            return CommandResult.text(
                f"Current session name: {current}\nUsage: /rename <name> | /rename clear"
            )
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
        for h in sorted(
            helpers_list, key=lambda x: (x.get("source") != "builtin", x.get("name", ""))
        )
    ]
    body = "\n".join(f"Warning: {w}" for w in warnings)
    return CommandResult.listing(items, body=body)


COMMAND_REGISTRY.register_terminal_only(
    "/session",
    "Show active session ID and file paths",
    immediate=True,
)


@COMMAND_REGISTRY.register(
    "/usage",
    "Show context window usage, cache hit rate, and session cost",
    immediate=True,
)
def _cmd_usage(rt: AgentRuntime, arg: str) -> CommandResult | None:
    del arg
    pct = rt.usage_stats.context_pct(rt.max_context_tokens)
    cache_pct = rt.usage_stats.cache_hit_rate * 100.0
    total_cache = (
        (rt.usage_stats.total_cached_tokens / rt.usage_stats.total_prompt_tokens * 100.0)
        if rt.usage_stats.total_prompt_tokens > 0
        else 0.0
    )
    overflow_note = ""
    if rt.usage_stats.is_overflowing(rt.max_context_tokens):
        overflow_note = (
            " ⚠ OVERFLOW: last prompt exceeds this model's context window"
            " (stale denominator or window too small — /compact or /model)"
        )
    return CommandResult.text(
        f"Last context:  {rt.usage_stats.prompt_tokens:,} / {rt.max_context_tokens:,} ({pct:.1f}%)\n"
        f"Last cache (CH):    {rt.usage_stats.cached_tokens:,} cached ({cache_pct:.1f}%)\n"
        f"Session total: {rt.usage_stats.total_prompt_tokens:,} in / "
        f"{rt.usage_stats.total_completion_tokens:,} out / "
        f"{rt.usage_stats.total_cached_tokens:,} cached ({total_cache:.1f}%)\n"
        f"Session cost:  {format_cost_usd(rt.usage_stats.total_cost_usd)}"
        + overflow_note
    )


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
def _cmd_reset(rt: AgentRuntime, arg: str) -> CommandResult | None:
    del arg
    rt.messages.clear()
    rt.cell_history.clear()
    rt.pending_images.clear()
    rt.usage_stats = TurnUsage()
    rt.total_elapsed_s = 0.0
    rt.turn_count = 0
    rt.kernel.restart()
    rt.active_session = Session.create(
        rt.cwd,
        sessions_dir=rt.active_session.sessions_dir,
        origin=rt.active_session.origin,
        provider=rt.provider_name,
        model=rt.model,
        effort=rt.effort,
    )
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
    "List running background jobs (bash and cron) with status and output",
    immediate=True,
)
def cmd_jobs(rt: AgentRuntime, arg: str) -> CommandResult | None:
    """List running background bash and cron jobs from the active kernel."""
    del arg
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
