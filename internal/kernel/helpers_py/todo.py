"""Task checklist helper backed by the host `todo.update` RPC."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

_todo_rpc: Callable[[Any], str] | None = None


def _set_todo_rpc(fn: Callable[[Any], str] | None) -> None:
    """Bind (or clear) the worker's host-RPC transport for `update_todo`."""
    global _todo_rpc
    _todo_rpc = fn


def update_todo(todos: list[dict[str, str]]) -> str:
    """Update the user-visible task checklist (`{text, status}` where status is pending|in_progress|completed, or `[]` to clear)."""
    if _todo_rpc is None:
        raise RuntimeError("update_todo is only available inside a Quartz kernel cell")
    return _todo_rpc(todos)
