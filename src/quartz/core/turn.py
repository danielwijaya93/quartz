"""Turn orchestration: run a turn, record it, persist it — with no front end.

`agent_loop` runs the model/kernel conversation; a turn also has to record the
ipython cells it produced, persist the session, and advance the session's timing
counters.

Nothing in this module imports from `tui/` or `cli/`: a transport passes a
`TurnView` (a `TurnObserver` plus the three turn-level hooks it can render) and
renders the `TurnOutcome` itself once the turn is over.
"""

from __future__ import annotations

import asyncio
import dataclasses
import enum
import inspect
import time
from typing import TYPE_CHECKING, Any, cast

from quartz.core.events import TurnObserver
from quartz.core.loop import TurnAborted, agent_loop
from quartz.core.todo import is_todo_complete
from quartz.storage.usage import UsageRecord, record_usage_event

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

__all__ = [
    "TurnOutcome",
    "TurnStatus",
    "TurnView",
    "run_interactive_turn",
    "run_turn",
]


class TurnView(TurnObserver):
    """The agent loop's observer, plus the turn-level hooks a transport renders.

    ``agent_loop`` only ever sees the `TurnObserver` half. The other three hooks
    bracket that call: `reset` before it (discard partial output from a previous
    turn), `finish` in its `finally` (emit anything still pending), and
    `show_final` after it (render an answer the provider did not stream).
    """

    def __init__(self) -> None:
        # A one-element list, not a bool: the loop's events and `run_turn` both
        # need to observe the same mutable flag.
        self.streamed_any: list[bool] = [False]

    def reset(self) -> None:
        """Discard any partial turn output."""

    def finish(self) -> None:
        """Emit any still-pending partial output and release turn-scoped resources."""

    def show_final(self, answer: str) -> None:
        """Render a non-streamed final answer."""


class TurnStatus(enum.Enum):
    """How a turn ended, so a front end can pick its own rendering."""

    OK = "ok"
    ABORTED = "aborted"
    INTERRUPTED = "interrupted"
    ERROR = "error"


@dataclasses.dataclass(slots=True)
class TurnOutcome:
    """Result of one interactive turn; only ``status`` is always meaningful."""

    status: TurnStatus
    tokens: int = 0
    completion_tokens: int = 0
    elapsed_s: float = 0.0
    error: BaseException | None = None


class _CellMetaObserver(TurnView):
    """Thin TurnView wrapper that records per-cell ok/duration by exact tool_call_id."""

    def __init__(self, inner: TurnView, session: Any) -> None:
        super().__init__()
        self._inner = inner
        self._session = session
        self._starts: dict[str, float] = {}
        self.recorded_ids: set[str] = set()

    def on_status(self, label: str | None) -> None:
        self._inner.on_status(label)

    def on_text_delta(self, text: str) -> None:
        self._inner.on_text_delta(text)

    def on_thinking_delta(self, text: str) -> None:
        self._inner.on_thinking_delta(text)

    def on_tool_call(self, tool_call_id: str, code: str) -> None:
        self._starts[tool_call_id] = time.monotonic()
        self._inner.on_tool_call(tool_call_id, code)

    def on_tool_result(self, tool_call_id: str, cell: Any) -> None:
        started = self._starts.pop(tool_call_id, None)
        duration = max(0.0, time.monotonic() - started) if started is not None else 0.0
        if tool_call_id and hasattr(self._session, "record_cell_meta"):
            self._session.record_cell_meta(tool_call_id, ok=bool(cell.ok), duration_s=duration)
            self.recorded_ids.add(tool_call_id)
        self._inner.on_tool_result(tool_call_id, cell)

    def on_compaction(self, result: Any) -> None:
        self._inner.on_compaction(result)

    def on_bash_notice(self, notice: str) -> None:
        self._inner.on_bash_notice(notice)

    def on_todo(self, todos: list[dict[str, str]]) -> None:
        self._inner.on_todo(todos)

    def on_steering(self, text: str) -> None:
        self._inner.on_steering(text)


def _record_cell_meta(rt: AgentRuntime, updated_msgs: list[dict[str, Any]], cell_start_idx: int) -> None:
    """Fallback for custom loop_fn doubles that append cell_history without observer callbacks."""
    if not hasattr(rt.active_session, "record_cell_meta"):
        return
    new_cells = rt.cell_history[cell_start_idx:]
    if not new_cells:
        return
    existing_meta = getattr(rt.active_session, "cell_meta", {})
    unrecorded_ids: list[str] = []
    for msg in updated_msgs:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            if tc.get("function", {}).get("name") != "ipython":
                continue
            tc_id = str(tc.get("id", ""))
            if tc_id and tc_id not in existing_meta:
                unrecorded_ids.append(tc_id)
    for tc_id, (_, res, dur) in zip(unrecorded_ids[-len(new_cells):], new_cells, strict=False):
        rt.active_session.record_cell_meta(tc_id, ok=res.ok, duration_s=dur)


async def run_turn(
    rt: AgentRuntime,
    view: TurnView,
    *,
    abort_event: asyncio.Event | None = None,
    steering_queue: asyncio.Queue[str] | None = None,
    loop_fn: Any = None,
) -> tuple[str, list[dict[str, Any]], int]:
    """Run one agent-loop turn for ``rt``, reporting every event to ``view``."""
    resolve_fn = getattr(rt.client, "resolve", None)
    if callable(resolve_fn):
        if inspect.iscoroutinefunction(resolve_fn):
            res = await resolve_fn()
        else:
            res = cast(Any, await asyncio.to_thread(resolve_fn))
        if len(res) == 5:
            client, pname, model, effort, resolved_ctx = res
            if resolved_ctx is not None:
                rt.max_context_tokens = int(resolved_ctx)
        else:
            client, pname, model, effort = res[:4]
        rt.client = client
        rt.provider_name = pname
        rt.model = model
        rt.effort = effort

    view.reset()
    cell_start_idx = len(rt.cell_history)
    def _record_usage(usage: Any, step_cost: float) -> None:
        record_usage_event(
            UsageRecord(
                session_id=rt.active_session.id,
                provider=rt.provider_name,
                model=rt.model,
                input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
                output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
                cache_read_tokens=int(getattr(usage, "cached_tokens", 0) or 0),
                cost_usd=step_cost,
            )
        )

    prev_recorder = rt.usage_stats.recorder
    rt.usage_stats.recorder = _record_usage
    effective_loop = loop_fn if loop_fn is not None else agent_loop

    loop_kwargs: dict[str, Any] = {}
    loop_params = inspect.signature(effective_loop).parameters
    if "todo_sink" in loop_params:
        session = rt.active_session
        if hasattr(session, "set_todos"):
            loop_kwargs["todo_sink"] = session
    if "initial_todos" in loop_params:
        session_todos = getattr(rt.active_session, "todos", None)
        if session_todos is not None:
            loop_kwargs["initial_todos"] = (
                list(session_todos) if session_todos and not is_todo_complete(session_todos) else []
            )
        else:
            loop_kwargs["initial_todos"] = None
    meta_observer = _CellMetaObserver(view, rt.active_session)
    try:
        call_res = effective_loop(
            rt.client,
            rt.model,
            rt.system_prompt,
            rt.messages,
            rt.kernel,
            max_context_tokens=rt.max_context_tokens,
            compact_reserve_tokens=rt.compact_reserve_tokens,
            keep_recent_tokens=rt.keep_recent_tokens,
            observer=meta_observer,
            usage_stats=rt.usage_stats,
            initial_prompt_tokens=rt.usage_stats.prompt_tokens,
            effort=rt.effort,
            abort_event=abort_event,
            steering_queue=steering_queue,
            progress_every=rt.progress_every,
            **loop_kwargs,
        )
        if inspect.isawaitable(call_res):
            answer, updated_msgs, tokens = await call_res
        else:
            answer, updated_msgs, tokens = call_res
    finally:
        rt.usage_stats.recorder = prev_recorder
        view.finish()
    if not meta_observer.recorded_ids:
        _record_cell_meta(rt, updated_msgs, cell_start_idx)
    if not view.streamed_any[0] and answer:
        view.show_final(answer)
    return answer, updated_msgs, tokens


async def run_interactive_turn(
    rt: AgentRuntime,
    view: TurnView,
    *,
    abort_event: asyncio.Event | None = None,
    steering_queue: asyncio.Queue[str] | None = None,
    loop_fn: Any = None,
) -> TurnOutcome:
    """Run one turn and keep the session's bookkeeping in step, then report how it ended."""
    started = time.monotonic()
    before_messages = list(rt.messages)
    before_todos = [dict(item) for item in (getattr(rt.active_session, "todos", None) or ())]
    start_completion_tokens = rt.usage_stats.total_completion_tokens
    try:
        _, rt.messages, tokens = await run_turn(
            rt,
            view,
            abort_event=abort_event,
            steering_queue=steering_queue,
            loop_fn=loop_fn,
        )
    except TurnAborted:
        await asyncio.to_thread(rt.kernel.interrupt)
        await asyncio.to_thread(rt.persist)
        return TurnOutcome(TurnStatus.ABORTED, elapsed_s=time.monotonic() - started)
    except asyncio.CancelledError:
        if abort_event is not None and abort_event.is_set():
            await asyncio.to_thread(rt.kernel.interrupt)
            await asyncio.to_thread(rt.persist)
            return TurnOutcome(TurnStatus.ABORTED, elapsed_s=time.monotonic() - started)
        raise
    except KeyboardInterrupt:
        await asyncio.to_thread(rt.kernel.interrupt)
        return TurnOutcome(TurnStatus.INTERRUPTED, elapsed_s=time.monotonic() - started)
    except Exception as exc:
        rt.messages[:] = before_messages
        session = rt.active_session
        if hasattr(session, "set_todos") and getattr(session, "todos", None) != before_todos:
            session.set_todos(before_todos)
        return TurnOutcome(TurnStatus.ERROR, elapsed_s=time.monotonic() - started, error=exc)
    elapsed = time.monotonic() - started
    completion_tokens = max(0, rt.usage_stats.total_completion_tokens - start_completion_tokens)
    rt.total_elapsed_s += elapsed
    rt.turn_count += 1
    await asyncio.to_thread(rt.persist)
    return TurnOutcome(TurnStatus.OK, tokens=tokens, completion_tokens=completion_tokens, elapsed_s=elapsed)
