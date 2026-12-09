"""Structured task list: model-owned steps the harness counts and renders.

The todo list serves two different jobs, and conflating them is what made
the denominator shrink during exploration:

- **Exploration (unconfirmed):** a fluid working set while the agent is
  still discovering what the task is. The model rewrites it freely; nothing
  is pinned and no counter is shown. It still persists and is re-injected
  after compaction so the model keeps its bearings.
- **Agreed plan (confirmed):** once the user has agreed to a plan, the
  model resends the list with ``plan_confirmed=true``. From then on the
  list is canonical: pinned in the dock with an ``x/y steps`` counter, and
  completion is sticky/denominator-preserving.

``plan_confirmed`` is model-attested (option A): the model sets it when the
user has approved a presented plan — or immediately in headless runs, where
there is no user to agree with. A harness-owned plan gate is the documented
long-term direction, not built here. The flag lives on the session
(``Session.plan_confirmed``), reset only by an explicit empty list.

Validation is strict about shape and lenient about content: unknown statuses
and blank items are rejected with an error the model can act on, while
oversized lists are truncated rather than refused so a runaway list can never
wedge a turn.
"""

from __future__ import annotations

import dataclasses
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
    "TodoState",
    "TodoStatus",
    "TodoStore",
    "apply_todos",
    "count_completed",
    "execute_todo_calls",
    "format_todo_context",
    "format_todo_progress_line",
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

    def set_todos(self, todos: list[TodoItem], *, plan_confirmed: bool = False) -> Any:
        """Store the list (and confirmation state) from one update_todo call."""


type TodoItem = dict[str, str]
"""One step: ``{"text": str, "status": TodoStatus value}``."""


@dataclasses.dataclass(slots=True)
class TodoState:
    """In-turn mutable todo list plus plan-confirmation latch."""

    items: list[TodoItem] = dataclasses.field(default_factory=list)
    confirmed: bool = False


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


def parse_todo_arguments(arguments: Any) -> tuple[list[TodoItem], bool]:
    """Normalize raw ``arguments`` into `(items, plan_confirmed)`.

    Accepts the decoded JSON object (the common case) or a raw JSON string;
    anything else raises ``ValueError`` so the loop can hand the model a
    tool-result error instead of crashing the turn. ``plan_confirmed``
    defaults to False and must be a real bool when present.
    """
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("`update_todo` arguments are not valid JSON.") from exc
    if not isinstance(arguments, dict):
        raise ValueError("`update_todo` arguments must be a JSON object with a `todos` list.")
    confirmed = arguments.get("plan_confirmed", False)
    if not isinstance(confirmed, bool):
        raise ValueError("`plan_confirmed` must be a boolean.")
    return normalize_todos(arguments.get("todos")), confirmed


def merge_todos(existing: Sequence[TodoItem], incoming: Sequence[TodoItem], *, plan_confirmed: bool = False) -> list[TodoItem]:
    """Merge one `update_todo` payload into the stored list.

    Unconfirmed (exploration): plain replace — the payload *is* the new
    working set, completed steps included only if resent.

    Confirmed (agreed plan): monotonic — completion is sticky. A completed
    step stays completed and stays in the list even when a later payload
    omits it or tries to move it back; matching is by normalized text plus
    occurrence order. The denominator therefore never shrinks mid-plan.

    An empty *incoming* list is the explicit clear in both modes.
    """
    if not incoming:
        return []
    if not plan_confirmed:
        return [dict(item) for item in incoming]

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

    # Retain completed items the payload omitted, at their prior positions.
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


def format_todo_progress_line(items: Sequence[TodoItem]) -> str:
    """The ``x/y steps`` footer shown above the pinned list."""
    return f"{count_completed(items)}/{len(items)} steps"


def format_todo_context(items: Sequence[TodoItem], *, plan_confirmed: bool = False) -> str:
    """Render the list as model-visible context (post-compaction re-injection)."""
    if not items:
        return ""
    lines = render_todo_lines(items)
    kind = "confirmed plan" if plan_confirmed else "unconfirmed working set"
    return f"[todo] Current task list ({kind}):\n" + "\n".join(lines)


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


def todo_items_from_messages(messages: Iterable[Any]) -> tuple[list[TodoItem], bool]:
    """Recover `(items, plan_confirmed)` from a transcript, or `([], False)`.

    Folds the model's ``update_todo`` calls through `merge_todos` in log
    order — unconfirmed calls replace, confirmed calls merge stickily, and
    confirmation latches on at the first confirmed call (an empty payload
    clears items but keeps an already-latched confirmation only if a later
    call reconfirms; simpler: confirmation is whatever the *last* applied
    call's merged state says — see `apply_todos`). Malformed historical
    calls are skipped, not raised.
    """
    items: list[TodoItem] = []
    confirmed = False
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
                payload, call_confirmed = parse_todo_arguments(fn.get("arguments"))
            except ValueError:
                continue
            items, confirmed = apply_todos(items, confirmed, payload, call_confirmed)
    return items, confirmed


def apply_todos(
    existing: Sequence[TodoItem],
    existing_confirmed: bool,
    incoming: Sequence[TodoItem],
    incoming_confirmed: bool,
) -> tuple[list[TodoItem], bool]:
    """Advance `(items, confirmed)` by one update_todo payload.

    Confirmation latches: once confirmed, a later unconfirmed payload does
    not unconfirm the plan (the model would have to clear with an empty
    list, which also unconfirms). Merging is sticky iff the plan was
    already confirmed *before* this call — confirming in this very call
    makes this payload the canonical plan verbatim so exploration items do
    not leak into the agreed plan.
    """
    if not incoming:
        return [], False
    confirmed = existing_confirmed or incoming_confirmed
    return merge_todos(existing, incoming, plan_confirmed=existing_confirmed), confirmed


def execute_todo_calls(
    parsed_calls: list[tuple[str, str, str | None]],
    todo_indices: list[int],
    *,
    observer: Any,
    todo_sink: TodoStore | Callable[..., Any] | None,
    current_todos: list[TodoItem],
    current_confirmed: bool = False,
    progress: Any,
) -> tuple[dict[int, str], bool, bool]:
    """Validate and apply `update_todo` calls without a kernel round-trip.

    Returns `(results_by_index, visible_update, confirmed)`. Each valid
    call advances `(current_todos, current_confirmed)` via `apply_todos`,
    persists through `todo_sink` (protocol stores take `plan_confirmed=`;
    plain callables receive just the list), and notifies the observer with
    both. Only user-visible updates (confirmed plans or clearing a
    previously confirmed plan) settle the progress checkpointer. Invalid
    calls and sink failures answer with an error the model can act on and
    leave stored state untouched.
    """
    results: dict[int, str] = {}
    visible_update = False
    confirmed = current_confirmed
    for i in todo_indices:
        _, _, raw_arguments = parsed_calls[i]
        try:
            items, call_confirmed = parse_todo_arguments(raw_arguments or "")
        except ValueError as exc:
            results[i] = f"Error validating update_todo: {exc}"
            continue
        was_visible = confirmed and bool(current_todos)
        stored, new_confirmed = apply_todos(current_todos, confirmed, items, call_confirmed)
        if todo_sink is not None:
            try:
                if isinstance(todo_sink, TodoStore):
                    todo_sink.set_todos([dict(item) for item in stored], plan_confirmed=new_confirmed)
                else:
                    todo_sink([dict(item) for item in stored])  # type: ignore[operator]
            except Exception as exc:  # a broken store must not wedge the turn
                results[i] = f"Error persisting todo list: {exc}"
                continue
        current_todos[:] = stored
        confirmed = new_confirmed
        try:
            observer.on_todo([dict(item) for item in stored], plan_confirmed=confirmed)
        except Exception:
            logger.debug("TurnObserver.on_todo raised", exc_info=True)
        is_visible = confirmed and bool(stored)
        if was_visible or is_visible:
            progress.note_todo_update()
            visible_update = True
        if stored:
            suffix = "" if confirmed else " (unconfirmed working set — not shown to the user yet)"
            results[i] = (
                f"Todo list updated: {format_todo_progress_line(stored)} completed.{suffix} "
                "Keep this list current as steps finish."
            )
        else:
            results[i] = "Todo list cleared."
    return results, visible_update, confirmed


def tool_calls_include_valid_todo(
    tool_calls: Sequence[ToolCallDict],
    *,
    plan_confirmed: bool = False,
) -> bool:
    """True when any `update_todo` call in this response is user-visible.

    Unconfirmed working sets stay private and are not rendered to the user,
    so they do not settle an owed `[progress]` checkpoint.
    """
    confirmed = plan_confirmed
    for tc in tool_calls:
        fn = tc.get("function") or {}
        if fn.get("name") != TODO_TOOL_NAME:
            continue
        try:
            items, call_confirmed = parse_todo_arguments(fn.get("arguments") or "")
        except ValueError:
            continue
        was_visible = confirmed
        confirmed = bool(items) and (confirmed or call_confirmed)
        if was_visible or confirmed:
            return True
    return False
