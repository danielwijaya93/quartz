"""Rendering for the ``bash_done`` notices the loop injects.

A background job is silent by construction -- ``bash()`` hands back a handle and
the session moves on -- so the only thing that breaks the silence is the job
finishing. The worker emits a ``bash_done`` event, and this module turns it into
the ``[bash-done]`` harness notice the model reads on its next turn.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

logger = logging.getLogger(__name__)

__all__ = [
    "all_bash_jobs",
    "drain_runtime_bash_events",
    "format_bash_events",
    "format_job_check_every",
    "has_pending_kernel_events",
    "interrupt_kernel",
    "is_bash_notice_text",
    "job_kind_tag",
    "kill_bash_job",
    "normalize_tail_body",
    "query_running_bash",
    "read_bash_output",
    "read_bash_tail",
    "running_bash_count",
    "running_bash_jobs",
    "wait_kernel_event",
]


def _notice(header: str, command: str, tail: str) -> str:
    body = f"{header}\ncommand: {command}"
    tail = tail.rstrip()
    if tail:
        body += f"\ntail:\n{tail}"
    return body


def format_bash_events(events: list[dict[str, Any]]) -> str | None:
    """Format background ``bash_done`` events as harness notices."""
    notices: list[str] = []
    for ev in events:
        if ev.get("event") == "cron_fire":
            runs = ev.get("runs")
            max_runs = ev.get("max_runs")
            if max_runs is not None and runs is not None:
                run_part = f" run:{runs}/{max_runs}"
            elif runs is not None:
                run_part = f" run:{runs}"
            else:
                run_part = ""
            header = f'[cron id:{ev.get("id")} schedule:"{ev.get("schedule", "")}"{run_part}]'
            prompt = str(ev.get("prompt", "")).strip()
            notices.append(f"{header}\n{prompt}" if prompt else header)
            continue
        if ev.get("event") == "bash_tick":
            if ev.get("kind"):
                kind_tag = job_kind_tag(ev.get("kind"))
            elif ev.get("detached") is False:
                kind_tag = ""
            else:
                kind_tag = job_kind_tag("bash-detached")
            header = f"[bash-tick pid:{ev.get('pid')}]"
            if kind_tag:
                header += f" {kind_tag}"
            header += f" elapsed:{ev.get('elapsed')}s"
            if interval := format_job_check_every(ev):
                header += f" {interval}"
            notices.append(_notice(header, ev.get("command", ""), ev.get("tail") or ""))
            continue
        if ev.get("event") != "bash_done":
            continue
        header = (
            f"[bash-done pid:{ev.get('pid')} exit:{ev.get('exit_code')} "
            f"duration:{ev.get('duration')}s"
        )
        if ev.get("timed_out"):
            header += " timed_out:true"
        header += "]"
        notices.append(_notice(header, ev.get("command", ""), ev.get("tail") or ""))
    return "\n\n".join(notices) if notices else None


def is_bash_notice_text(text: str) -> bool:
    """Return True when *text* is a harness background notice (agent-only, not user chat)."""
    return text.lstrip().startswith(("[bash-done", "[bash-tick", "[bash-status", "[cron"))


def normalize_tail_body(raw: Any) -> str:
    """Normalise ``bash_tail``: kernels answer ``(ok, text)``, tests may pass text."""
    if isinstance(raw, tuple):
        ok, text = raw if len(raw) == 2 else (False, "")
        return str(text) if ok and text else ""
    return str(raw) if raw else ""


def running_bash_count(rt: AgentRuntime) -> int:
    """Safely return the number of running background bash jobs."""
    try:
        return int(getattr(rt.kernel, "running_bash_count", lambda: 0)())
    except Exception:
        return 0


def job_kind_tag(kind: object) -> str:
    """Return the explicit ``[tag]`` for a job kind (``bash-detached`` shows as ``detached``)."""
    raw = str(kind or "bash").strip() or "bash"
    tag = "detached" if raw == "bash-detached" else raw
    return f"[{tag}]"


def format_job_check_every(job: dict[str, Any]) -> str:
    """Return ``"every 5s"`` for a detached tick interval, or ``""`` when unset."""
    raw = job.get("check_every")
    if raw is None or isinstance(raw, bool):
        return ""
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return ""
    return f"every {seconds:g}s" if seconds > 0 else ""


def running_bash_jobs(rt: AgentRuntime) -> list[dict[str, Any]]:
    """Safely return metadata dicts for running background bash jobs."""
    try:
        jobs_fn = getattr(rt.kernel, "running_bash_jobs", None)
        return list(cast(Iterable[dict[str, Any]], jobs_fn())) if callable(jobs_fn) else []
    except Exception:
        return []


def all_bash_jobs(rt: AgentRuntime, *, finished_limit: int = 20) -> list[dict[str, Any]]:
    """Return running background jobs followed by recently finished jobs."""
    try:
        jobs_fn = getattr(rt.kernel, "all_bash_jobs", None)
        if callable(jobs_fn):
            return list(cast(Iterable[dict[str, Any]], jobs_fn(finished_limit=finished_limit)))
    except Exception:
        logger.debug("all_bash_jobs failed, falling back to running_bash_jobs", exc_info=True)
    return running_bash_jobs(rt)


def query_running_bash(rt: AgentRuntime) -> tuple[int, list[dict[str, Any]]]:
    """Return ``(count, jobs)`` for running background bash jobs."""
    return running_bash_count(rt), running_bash_jobs(rt)


def read_bash_tail(rt: AgentRuntime, pid: int | str, lines: int = 200) -> str:
    """Read and normalise the output tail for a background job."""
    query = getattr(rt.kernel, "bash_tail", None)
    if not callable(query):
        return ""
    try:
        return normalize_tail_body(query(pid, lines))
    except Exception:
        return ""


def read_bash_output(rt: AgentRuntime, pid: int | str, lines: int = 2000) -> str:
    """Read full buffered output for a background job (falling back to tail)."""
    query = getattr(rt.kernel, "bash_output", None)
    if callable(query):
        try:
            text = normalize_tail_body(query(pid))
            if text:
                return text
        except Exception:
            logger.debug("bash_output failed, falling back to bash_tail", exc_info=True)
    return read_bash_tail(rt, pid, lines)


def kill_bash_job(rt: AgentRuntime, pid: int | str) -> bool:
    """Terminate a running background job (or cancel a cron job) by PID/ID."""
    kill = getattr(rt.kernel, "kill_bash", None)
    try:
        return bool(kill(pid)) if callable(kill) else False
    except Exception:
        return False


def interrupt_kernel(rt: AgentRuntime) -> None:
    """Send an interrupt signal to the runtime's active kernel."""
    try:
        rt.kernel.interrupt()
    except Exception:
        logger.debug("Kernel interrupt failed", exc_info=True)


def has_pending_kernel_events(rt: AgentRuntime) -> bool:
    """Return True if the kernel has unread background events."""
    return bool(rt.kernel.has_pending_events())


async def wait_kernel_event(rt: AgentRuntime, timeout: float = 0.25) -> bool:
    """Wait up to *timeout* seconds for a background kernel event."""
    return bool(await rt.kernel.wait_event(timeout=timeout))


def drain_runtime_bash_events(rt: AgentRuntime) -> str | None:
    """Drain completed background bash events from the runtime kernel into messages."""
    from quartz.core.loop import drain_bash_events

    return drain_bash_events(rt.kernel, rt.messages)
