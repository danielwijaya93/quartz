"""Rendering for the ``bash_done`` notices the loop injects.

A background job is silent by construction -- ``bash()`` hands back a handle and
the session moves on -- so the only thing that breaks the silence is the job
finishing. The worker emits a ``bash_done`` event, and this module turns it into
the ``[bash-done]`` harness notice the model reads on its next turn.
"""

from __future__ import annotations

from typing import Any

__all__ = ["format_bash_events"]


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
