"""Background trigger watcher, cron matcher, and worker pool for Quartz Bots v2."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from quartz.bots import (
    BotSpec,
    BotStore,
    BotWakeupRun,
    TriggerConfig,
    WakeUpEvent,
    is_quiet_noop,
)
from quartz.core.turn import TurnStatus

logger = logging.getLogger(__name__)

WakeupOutcome = TurnStatus | str | tuple[TurnStatus | str, str] | None
WakeupCallback = Callable[[BotSpec, WakeUpEvent], Awaitable[WakeupOutcome]]
PollFetchCallback = Callable[[str], Awaitable[str]]

_FIELD_RANGES: tuple[tuple[int, int], ...] = (
    (0, 59),  # minute
    (0, 23),  # hour
    (1, 31),  # day of month
    (1, 12),  # month
    (0, 7),   # day of week (0 and 7 both represent Sunday)
)


def _parse_cron_field(field: str, min_val: int, max_val: int, *, is_dow: bool = False) -> set[int]:
    values: set[int] = set()
    for part in field.split(","):
        if not part:
            raise ValueError(f"Empty cron token in field {field!r}")
        if "/" in part:
            base, step_str = part.split("/", 1)
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"Cron step must be > 0 in {part!r}")
        else:
            base, step = part, 1

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            start_str, end_str = base.split("-", 1)
            start, end = int(start_str), int(end_str)
            if start > end or start < min_val or end > max_val:
                raise ValueError(f"Cron range out of bounds in {part!r}")
        else:
            if "/" in part:
                raise ValueError(f"Invalid stepped cron token {part!r}")
            val = int(base)
            if val < min_val or val > max_val:
                raise ValueError(f"Cron value out of bounds in {part!r}")
            start, end = val, val

        for num in range(start, end + 1, step):
            values.add(0 if (is_dow and num == 7) else num)
    return values


def cron_matches(expression: str, dt: datetime) -> bool:
    """Return True if a 5-field cron expression matches ``dt``."""
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError(f"Invalid cron expression (expected 5 fields): {expression!r}")

    # Convert Python weekday (Mon=0..Sun=6) to cron weekday (Sun=0..Sat=6).
    cron_dow = (dt.weekday() + 1) % 7
    targets = (dt.minute, dt.hour, dt.day, dt.month, cron_dow)

    for idx, (field, (min_v, max_v)) in enumerate(zip(fields, _FIELD_RANGES, strict=True)):
        allowed = _parse_cron_field(field, min_v, max_v, is_dow=(idx == 4))
        if targets[idx] not in allowed:
            return False
    return True


async def _default_run_wakeup(bot: BotSpec, event: WakeUpEvent) -> tuple[TurnStatus, str]:
    logger.info("Bot %s wake-up (%s: %s)", bot.id, event.source, event.event_id)
    return TurnStatus.OK, ""


async def _default_fetch_poll_url(url: str) -> str:
    import httpx

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.text[:32_000]


class BotRunner:
    """Coordinates cron/poll triggers and executes WakeUpEvents via a bounded worker pool."""

    def __init__(
        self,
        store: BotStore,
        run_wakeup: WakeupCallback | None = None,
        *,
        fetch_poll_url: PollFetchCallback | None = None,
        max_concurrent: int = 2,
        tick_interval_s: float = 15.0,
        max_queue_depth: int = 50,
    ) -> None:
        self._store = store
        self._run_wakeup: WakeupCallback = run_wakeup or _default_run_wakeup
        self._fetch_poll_url: PollFetchCallback = fetch_poll_url or _default_fetch_poll_url
        self._max_concurrent = max(1, int(max_concurrent))
        self._tick_interval_s = max(0.05, float(tick_interval_s))
        self._max_queue_depth = max(1, int(max_queue_depth))

        self._queue: deque[WakeUpEvent] = deque()
        self._queued_ids: set[str] = set()
        self._active_slots = 0
        self._last_cron_minute: dict[tuple[str, str], tuple[int, int, int, int, int]] = {}
        self._last_polled_at: dict[tuple[str, str], float] = {}
        self._loop_task: asyncio.Task[None] | None = None
        self._worker_tasks: set[asyncio.Task[None]] = set()
        self._wake_event = asyncio.Event()
        self._stopped = False

    @property
    def running(self) -> bool:
        return self._loop_task is not None and not self._loop_task.done()

    @property
    def active_count(self) -> int:
        return self._active_slots

    @property
    def queue_depth(self) -> int:
        return len(self._queue)

    def notify_queue(self) -> None:
        """Wake the runner loop immediately when new wake-up events are enqueued."""
        self._wake_event.set()

    def enqueue_wakeup(self, event: WakeUpEvent) -> bool:
        """Enqueue a WakeUpEvent if not already queued and within queue capacity."""
        if event.event_id in self._queued_ids:
            return False
        bot_queued = sum(1 for item in self._queue if item.bot_id == event.bot_id)
        if bot_queued >= self._max_queue_depth:
            return False
        self._queue.append(event)
        self._queued_ids.add(event.event_id)
        self._wake_event.set()
        return True

    def start(self) -> None:
        if self.running:
            return
        self._stopped = False
        self._wake_event.clear()
        self._loop_task = asyncio.create_task(self._run_loop(), name="quartz-bot-runner")

    async def stop(self) -> None:
        self._stopped = True
        self._wake_event.set()
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
            self._loop_task = None
        for task in list(self._worker_tasks):
            task.cancel()
        if self._worker_tasks:
            await asyncio.gather(*self._worker_tasks, return_exceptions=True)
            self._worker_tasks.clear()

    async def _run_loop(self) -> None:
        while not self._stopped:
            self._wake_event.clear()
            try:
                await self.tick_once()
                await self.dispatch_available()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("BotRunner loop tick failed", exc_info=True)

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake_event.wait(), timeout=self._tick_interval_s)

    async def tick_once(self, now: datetime | None = None) -> None:
        """Evaluate all enabled bots' cron and poll triggers once."""
        current = now or datetime.now(UTC)
        bots = await asyncio.to_thread(self._store.list_bots)
        for bot in bots:
            if not bot.enabled:
                continue
            for trigger in bot.wakeups.triggers:
                if trigger.type == "cron":
                    self._tick_cron_trigger(bot, trigger, current)
                elif trigger.type == "poll":
                    await self._tick_poll_trigger(bot, trigger, current.timestamp())

    def _tick_cron_trigger(self, bot: BotSpec, trigger: TriggerConfig, now_utc: datetime) -> None:
        try:
            tz = ZoneInfo(trigger.timezone or "UTC")
        except Exception:
            logger.warning("Invalid timezone %r for bot %s trigger %s", trigger.timezone, bot.id, trigger.id)
            return
        local_dt = now_utc.astimezone(tz)
        minute_key = (local_dt.year, local_dt.month, local_dt.day, local_dt.hour, local_dt.minute)
        key = (bot.id, trigger.id)
        if self._last_cron_minute.get(key) == minute_key:
            return
        try:
            matched = cron_matches(trigger.expression, local_dt)
        except ValueError:
            logger.warning(
                "Invalid cron expression for bot %s trigger %s: %r",
                bot.id,
                trigger.id,
                trigger.expression,
            )
            return
        if not matched:
            return

        self._last_cron_minute[key] = minute_key
        event = WakeUpEvent(
            event_id=f"cron:{bot.id}:{trigger.id}:{local_dt.strftime('%Y-%m-%dT%H:%M')}",
            bot_id=bot.id,
            source="cron",
            sender=f"cron:{trigger.id}",
            thread_key=f"cron:{trigger.id}",
            trust_level="owner",
            payload=trigger.instruction or f"Scheduled cron wake-up at {local_dt.isoformat()}",
            created_at=now_utc.timestamp(),
        )
        self.enqueue_wakeup(event)

    async def _tick_poll_trigger(
        self, bot: BotSpec, trigger: TriggerConfig, now_ts: float
    ) -> None:
        key = (bot.id, trigger.id)
        last = self._last_polled_at.get(key)
        if last is not None and (now_ts - last) < trigger.interval_seconds:
            return
        self._last_polled_at[key] = now_ts

        payload_text = trigger.instruction or ""
        if trigger.poll_url.strip():
            try:
                fetched = await self._fetch_poll_url(trigger.poll_url.strip())
                payload_text = f"{payload_text}\n\n{fetched}".strip() if payload_text else fetched
            except Exception as exc:
                logger.warning("Poll fetch failed for bot %s trigger %s: %s", bot.id, trigger.id, exc)
                return

        event = WakeUpEvent(
            event_id=f"poll:{bot.id}:{trigger.id}:{int(now_ts)}",
            bot_id=bot.id,
            source="poll",
            sender=trigger.poll_url.strip() or f"poll:{trigger.id}",
            thread_key=f"poll:{trigger.id}",
            trust_level="untrusted",
            payload=payload_text,
            created_at=now_ts,
        )
        self.enqueue_wakeup(event)

    def _dequeue_enabled_event(self) -> tuple[BotSpec, WakeUpEvent] | None:
        while self._queue:
            event = self._queue.popleft()
            self._queued_ids.discard(event.event_id)
            bot = self._store.get_bot(event.bot_id)
            if bot is not None and bot.enabled:
                return bot, event
        return None

    async def dispatch_available(self) -> int:
        """Dequeue and start worker tasks up to ``max_concurrent``."""
        started = 0
        while self._active_slots < self._max_concurrent:
            pair = await asyncio.to_thread(self._dequeue_enabled_event)
            if pair is None:
                break
            bot, event = pair
            self._active_slots += 1
            started += 1
            task = asyncio.create_task(
                self._execute_wakeup(bot, event),
                name=f"bot-worker-{bot.id}-{event.event_id[:8]}",
            )
            self._worker_tasks.add(task)
            task.add_done_callback(self._worker_tasks.discard)
        return started

    async def _execute_wakeup(self, bot: BotSpec, event: WakeUpEvent) -> None:
        run_id = uuid.uuid4().hex
        started_at = time.time()
        slot_released = False
        run = BotWakeupRun(
            run_id=run_id,
            bot_id=bot.id,
            source=event.source,
            sender=event.sender,
            trust_level=event.trust_level,
            status="running",
            summary="",
            created_at=started_at,
            finished_at=None,
        )
        try:
            await asyncio.to_thread(self._store.record_wakeup_run, run)
            outcome = await self._run_wakeup(bot, event)
            status_val: TurnStatus | str | None
            summary = ""
            if isinstance(outcome, tuple):
                status_val, summary = outcome
            else:
                status_val = outcome

            run_status = "ok"
            if status_val in (TurnStatus.WAITING_PERMISSION, TurnStatus.WAITING_PERMISSION.value):
                run_status = "waiting_permission"
                self._active_slots = max(0, self._active_slots - 1)
                slot_released = True
                self._wake_event.set()
            elif status_val in (TurnStatus.ERROR, TurnStatus.ERROR.value):
                run_status = "error"
            elif status_val in (
                TurnStatus.INTERRUPTED,
                TurnStatus.INTERRUPTED.value,
                TurnStatus.ABORTED,
                TurnStatus.ABORTED.value,
            ):
                run_status = "cancelled"
            elif bot.wakeups.quiet_runs and is_quiet_noop(summary):
                run_status = "quiet_noop"

            run.status = run_status
            run.summary = summary
            run.finished_at = time.time()
            await asyncio.to_thread(self._store.record_wakeup_run, run)
        except asyncio.CancelledError:
            run.status = "cancelled"
            run.summary = "cancelled"
            run.finished_at = time.time()
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self._store.record_wakeup_run, run)
            raise
        except Exception as exc:
            logger.exception("Bot %s wake-up %s failed", bot.id, event.event_id)
            run.status = "error"
            run.summary = str(exc)[:240]
            run.finished_at = time.time()
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self._store.record_wakeup_run, run)
        finally:
            if not slot_released:
                self._active_slots = max(0, self._active_slots - 1)
                self._wake_event.set()
