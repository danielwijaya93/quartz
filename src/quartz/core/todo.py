"""Structured task list: model-owned steps the harness counts and renders.

Every non-empty `update_todo` call pins in the dock with an ``x/y steps``
counter, persists on the session (with transcript recovery as fallback),
and re-injects after compaction. Completion is sticky/denominator-preserving
once steps are marked completed; passing an explicit empty list clears the
checklist.

Validation is strict about shape and lenient about content: unknown statuses
and blank items are rejected with an error the model can act on, while
oversized lists are truncated rather than refused so a runaway list can never
wedge a turn.
"""

from __future__ import annotations

import enum
import json
import logging
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Sequence
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from quartz.providers.types import ToolCallDict

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_TODO_ITEMS",
    "MAX_TODO_TEXT_CHARS",
    "TODO_TOOL_NAME",
    "TodoItem",
    "TodoStatus",
    "TodoStore",
    "count_completed",
    "execute_todo_calls",
    "format_todo_context",
    "format_todo_progress_line",
    "is_todo_complete",
    "merge_todos",
    "normalize_todos",
    "parse_todo_arguments",
    "render_todo_lines",
    "tool_calls_include_valid_todo",
]

TODO_TOOL_NAME = "update_todo"

MAX_TODO_ITEMS = 20
MAX_TODO_TEXT_CHARS = 120


class TodoStatus(enum.StrEnum):
    """Lifecycle of one step in the task list."""

    PENDING = "pending"
    ACTIVE = "active"
    COMPLETED = "completed"


@runtime_checkable
class TodoStore(Protocol):
    """Persistence port for the task list (Session satisfies it structurally).

    The loop depends on this protocol rather than calling `Session.set_todos`
    directly, so tests pass a recording double and the ratchet on `agent_loop`
    parameters stays free of `Callable` annotations.
    """

    def set_todos(self, todos: list[TodoItem]) -> Any:
        """Store the list from one update_todo call."""


type TodoItem = dict[str, str]
"""One step: ``{"text": str, "status": TodoStatus value}``."""


def normalize_todos(raw: Any) -> list[TodoItem]:
    """Validate an untrusted ``todos`` payload into a clean list of items.

    Returns items in input order, capped at :data:`MAX_TODO_ITEMS` with text
    truncated to :data:`MAX_TODO_TEXT_CHARS`. Raises ``ValueError`` with a
    model-actionable message for anything malformed: wrong container type,
    non-object items, missing/blank text, or unknown statuses.
    """
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError("`todos` must be a list of {text, status} objects.")
    items: list[TodoItem] = []
    for position, entry in enumerate(raw[:MAX_TODO_ITEMS]):
        if not isinstance(entry, dict):
            raise ValueError(f"todos[{position}] must be an object with text and status.")
        text = entry.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"todos[{position}] needs non-empty text.")
        raw_status = entry.get("status", TodoStatus.PENDING.value)
        try:
            status = TodoStatus(str(raw_status))
        except ValueError:
            raise ValueError(
                f"todos[{position}] has unknown status {raw_status!r}; "
                f"use one of: {', '.join(s.value for s in TodoStatus)}."
            ) from None
        items.append({"text": " ".join(text.split())[:MAX_TODO_TEXT_CHARS], "status": status.value})
    return items


def parse_todo_arguments(arguments: Any) -> list[TodoItem]:
    """Normalize raw ``arguments`` into a validated list of todo items.

    Accepts the decoded JSON object (the common case) or a raw JSON string;
    anything else raises ``ValueError`` so the loop can hand the model a
    tool-result error instead of crashing the turn.
    """
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("`update_todo` arguments are not valid JSON.") from exc
    if not isinstance(arguments, dict):
        raise ValueError("`update_todo` arguments must be a JSON object with a `todos` list.")
    return normalize_todos(arguments.get("todos"))


def merge_todos(existing: Sequence[TodoItem], incoming: Sequence[TodoItem]) -> list[TodoItem]:
    """Merge one `update_todo` payload into the stored list monotonically.

    Completion is sticky: a completed step stays completed and stays in the
    list even when a later payload omits it or tries to move it back;
    matching is by normalized text plus occurrence order. The denominator
    therefore never shrinks mid-plan.

    An empty *incoming* list is the explicit clear.
    """
    if not incoming:
        return []

    existing_items = [dict(item) for item in existing]
    # Index existing items by normalized text -> queue of positions.
    queues: dict[str, deque[int]] = defaultdict(deque)
    for pos, item in enumerate(existing_items):
        queues[" ".join(item.get("text", "").split())].append(pos)

    matched_existing: set[int] = set()
    merged: list[TodoItem] = []
    for item in incoming:
        key = " ".join(item.get("text", "").split())
        status = item.get("status", TodoStatus.PENDING.value)
        if queues.get(key):
            pos = queues[key].popleft()
            matched_existing.add(pos)
            if existing_items[pos].get("status") == TodoStatus.COMPLETED.value:
                status = TodoStatus.COMPLETED.value
        merged.append({"text": item.get("text", ""), "status": status})

    # Retain completed items the payload omitted, at their prior positions,
    # while a plan is still in progress. Once every prior step was completed,
    # a subsequent payload omitting them starts a fresh list cleanly.
    if not is_todo_complete(existing_items):
        retained = [
            (pos, dict(item))
            for pos, item in enumerate(existing_items)
            if pos not in matched_existing and item.get("status") == TodoStatus.COMPLETED.value
        ]
        for pos, item in retained:
            # Original index, clamped: payload items before it shift it right.
            insert_at = min(pos, len(merged))
            # Count retained/incoming items already placed that originally sat
            # at or before pos is unknowable cheaply; clamp keeps order stable
            # enough for display while guaranteeing presence.
            merged.insert(insert_at, item)

    if len(merged) > MAX_TODO_ITEMS:
        completed = [item for item in merged if item.get("status") == TodoStatus.COMPLETED.value]
        rest = [item for item in merged if item.get("status") != TodoStatus.COMPLETED.value]
        merged = (completed + rest)[:MAX_TODO_ITEMS]
    return merged


def count_completed(items: Sequence[TodoItem]) -> int:
    """How many items are marked completed."""
    return sum(1 for item in items if item.get("status") == TodoStatus.COMPLETED.value)


def is_todo_complete(items: Sequence[TodoItem]) -> bool:
    """True when every step in a non-empty task list is marked completed."""
    return bool(items) and count_completed(items) == len(items)


def format_todo_progress_line(items: Sequence[TodoItem]) -> str:
    """The ``x/y steps`` footer shown above the pinned list."""
    return f"{count_completed(items)}/{len(items)} steps"


def format_todo_context(items: Sequence[TodoItem]) -> str:
    """Render the list as model-visible context (post-compaction re-injection)."""
    if not items or is_todo_complete(items):
        return ""
    lines = render_todo_lines(items)
    return "[todo] Current task list:\n" + "\n".join(lines)


def render_todo_lines(items: Sequence[TodoItem]) -> list[str]:
    """Render items as plain-text lines for model-visible context.

    The TUI renders its own styled variant (`render_todo_panel`); this
    plain form exists so compaction re-injection stays terminal-free.
    Ordering is the model's.
    """
    lines: list[str] = []
    for item in items:
        status = item.get("status", TodoStatus.PENDING.value)
        text = item.get("text", "")
        marker = {
            TodoStatus.COMPLETED.value: "[x]",
            TodoStatus.ACTIVE.value: "[>]",
            TodoStatus.PENDING.value: "[ ]",
        }.get(status, "[ ]")
        lines.append(f"{marker} {text}")
    return lines


def todo_items_from_messages(messages: Iterable[Any]) -> list[TodoItem]:
    """Recover the latest task list from a transcript, or `[]`.

    Folds the model's ``update_todo`` calls through `merge_todos` in log
    order so omitted completed steps remain sticky. Malformed historical
    calls are skipped, not raised.
    """
    items: list[TodoItem] = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or ():
            if not isinstance(call, dict):
                continue
            fn = call.get("function") or {}
            if fn.get("name") != TODO_TOOL_NAME:
                continue
            try:
                payload = parse_todo_arguments(fn.get("arguments"))
            except ValueError:
                continue
            items = merge_todos(items, payload)
    return items


def execute_todo_calls(
    parsed_calls: list[tuple[str, str, str | None]],
    todo_indices: list[int],
    *,
    observer: Any,
    todo_sink: TodoStore | Callable[..., Any] | None,
    current_todos: list[TodoItem],
    progress: Any,
) -> tuple[dict[int, str], bool]:
    """Validate and apply `update_todo` calls without a kernel round-trip.

    Returns `(results_by_index, applied_any)`. Each valid call merges into
    `current_todos` via `merge_todos`, persists through `todo_sink`,
    notifies the observer, and settles the progress checkpointer. Invalid
    calls and sink failures answer with an error the model can act on and
    leave stored state untouched.
    """
    results: dict[int, str] = {}
    applied = False
    for i in todo_indices:
        _, _, raw_arguments = parsed_calls[i]
        try:
            items = parse_todo_arguments(raw_arguments or "")
        except ValueError as exc:
            results[i] = f"Error validating update_todo: {exc}"
            continue
        stored = merge_todos(current_todos, items)
        if todo_sink is not None:
            try:
                if isinstance(todo_sink, TodoStore):
                    todo_sink.set_todos([dict(item) for item in stored])
                else:
                    todo_sink([dict(item) for item in stored])  # type: ignore[operator]
            except Exception as exc:  # a broken store must not wedge the turn
                results[i] = f"Error persisting todo list: {exc}"
                continue
        current_todos[:] = stored
        try:
            observer.on_todo([dict(item) for item in stored])
        except Exception:
            logger.debug("TurnObserver.on_todo raised", exc_info=True)
        progress.note_todo_update()
        applied = True
        if stored:
            results[i] = (
                f"Todo list updated: {format_todo_progress_line(stored)} completed. "
                "Keep this list current as steps finish."
            )
        else:
            results[i] = "Todo list cleared."
    return results, applied


def tool_calls_include_valid_todo(tool_calls: Sequence[ToolCallDict]) -> bool:
    """True when any `update_todo` call in this response carries a valid list."""
    for tc in tool_calls:
        fn = tc.get("function") or {}
        if fn.get("name") != TODO_TOOL_NAME:
            continue
        try:
            parse_todo_arguments(fn.get("arguments") or "")
        except ValueError:
            continue
        return True
    return False
