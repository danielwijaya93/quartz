"""Background proactive schedule & heartbeat runner for Quartz Bot in `quartz web`."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from typing import Any

from quartz.bots.schedules import BotSchedule, BotScheduleStore
from quartz.bots.store import BotConfig, BotRegistry, BotStore, default_bots_dir
from quartz.bots.turn import prepare_bot_turn
from quartz.web.push import _compact_push_body

logger = logging.getLogger(__name__)

__all__ = ["BotScheduler"]

_SCRIPT_TIMEOUT_S = 120.0


def _wrap_check_script(script: str, marker: str) -> str:
    """Wrap a check script with a ``trigger(prompt)`` helper and JSON sentinel."""
    return (
        "__quartz_triggers = []\n"
        "def trigger(prompt):\n"
        "    _t = str(prompt).strip()\n"
        "    if _t:\n"
        "        __quartz_triggers.append(_t)\n"
        f"{script}\n"
        f"print({marker!r} + __import__('json').dumps(__quartz_triggers))\n"
    )


def _parse_triggered_prompts(stdout: str, marker: str) -> list[str]:
    """Extract prompts emitted via ``trigger(...)`` from cell stdout."""
    idx = stdout.rfind(marker)
    if idx == -1:
        return []
    line = stdout[idx + len(marker) :].splitlines()[0].strip()
    try:
        parsed = json.loads(line)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item).strip() for item in parsed if str(item).strip()]


def _extract_last_assistant_summary(messages: list[dict[str, Any]], max_len: int = 180) -> str:
    """Return a concise single-line summary from the most recent assistant message."""
    for msg in reversed(messages):
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return _compact_push_body(content, max_length=max_len)
        if isinstance(content, list):
            parts = [
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            joined = " ".join(p.strip() for p in parts if p.strip())
            if joined:
                return _compact_push_body(joined, max_length=max_len)
    return "Completed scheduled check."


class BotScheduler:
    """Polls `BotScheduleStore` and runs due proactive bot turns inside `quartz web`."""

    def __init__(
        self,
        ctx: Any,
        *,
        poll_interval_s: float = 15.0,
        bot_store: BotStore | None = None,
        schedule_store: BotScheduleStore | None = None,
    ) -> None:
        self._ctx = ctx
        self._poll_interval_s = max(1.0, float(poll_interval_s))
        self._bot_store = bot_store
        self._schedule_store = schedule_store
        self._task: asyncio.Task[None] | None = None
        self._running_ids: set[str] = set()

    def _bot_entries(self) -> list[tuple[BotStore, BotConfig, BotScheduleStore]]:
        if self._bot_store is not None or self._schedule_store is not None:
            bot_store = self._bot_store or BotStore()
            sched_store = self._schedule_store or BotScheduleStore(bot_store.root)
            return [(bot_store, bot_store.load_config(), sched_store)]
        # A poll must not create ~/.quartz/bots: BotRegistry() seeds the default bot on
        # first listing, so an idle server would write into the user's home.
        if not default_bots_dir().is_dir():
            return []
        return [
            (store, cfg, BotScheduleStore(store.root))
            for store, cfg in BotRegistry().list_bots()
        ]

    @staticmethod
    def _run_key(bot_id: str, schedule_id: str) -> str:
        return f"{bot_id}:{schedule_id}"

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop(), name="quartz-bot-scheduler")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("BotScheduler tick failed", exc_info=True)
            await asyncio.sleep(self._poll_interval_s)

    async def tick(self, *, now: float | None = None) -> list[str]:
        """Find and dispatch all due enabled schedules across all bots."""
        ts = now if now is not None else time.time()
        entries = await asyncio.to_thread(self._bot_entries)
        triggered: list[str] = []
        for bot_store, cfg, sched_store in entries:
            schedules = await asyncio.to_thread(sched_store.list_schedules)
            for sched in schedules:
                run_key = self._run_key(bot_store.bot_id, sched.id)
                if not sched.enabled or run_key in self._running_ids:
                    continue
                if sched.next_run_at is None or sched.next_run_at > ts:
                    continue
                ok = await self._dispatch_schedule(
                    sched,
                    bot_store=bot_store,
                    cfg=cfg,
                    sched_store=sched_store,
                    advance_next=True,
                )
                if ok:
                    triggered.append(sched.id)
        return triggered

    async def trigger_now(self, schedule_id: str, *, bot_id: str | None = None) -> BotSchedule:
        """Immediately trigger a schedule by ID without waiting for its next cron tick."""
        entries = await asyncio.to_thread(self._bot_entries)
        target: tuple[BotStore, BotConfig, BotScheduleStore, BotSchedule] | None = None
        for bot_store, cfg, sched_store in entries:
            if bot_id is not None and bot_store.bot_id != bot_id:
                continue
            sched = await asyncio.to_thread(sched_store.get, schedule_id)
            if sched is not None:
                target = (bot_store, cfg, sched_store, sched)
                break
        if target is None:
            raise KeyError(f"Schedule {schedule_id} not found")
        bot_store, cfg, sched_store, sched = target
        run_key = self._run_key(bot_store.bot_id, sched.id)
        if run_key in self._running_ids:
            raise ValueError(f"Schedule {sched.name!r} is already running.")
        ok = await self._dispatch_schedule(
            sched,
            bot_store=bot_store,
            cfg=cfg,
            sched_store=sched_store,
            advance_next=False,
        )
        if not ok:
            raise ValueError("Bot session is currently busy with another turn. Try again shortly.")
        updated = await asyncio.to_thread(sched_store.get, schedule_id)
        return updated or sched

    async def _dispatch_schedule(
        self,
        sched: BotSchedule,
        *,
        bot_store: BotStore,
        cfg: BotConfig,
        sched_store: BotScheduleStore,
        advance_next: bool,
    ) -> bool:
        from quartz.web.routes.bot import _ensure_bot_session_id

        session_id = await asyncio.to_thread(_ensure_bot_session_id, self._ctx, bot_store, cfg)
        ws = await asyncio.to_thread(self._ctx.manager.get_or_load_session, session_id)
        if ws is None:
            logger.warning("BotScheduler could not load bot session %s", session_id)
            return False
        if ws.turn_running:
            return False

        run_key = self._run_key(bot_store.bot_id, sched.id)
        self._running_ids.add(run_key)
        await asyncio.to_thread(
            sched_store.record_run,
            sched.id,
            status="running",
            advance_next=advance_next,
        )

        restore_bot = await asyncio.to_thread(prepare_bot_turn, ws.runtime, bot_store, cfg)

        if sched.script.strip():
            outcome, prompt_body = await self._run_check_script(ws, sched)
            if outcome == "skip":
                with contextlib.suppress(Exception):
                    restore_bot()
                self._running_ids.discard(run_key)
                await asyncio.to_thread(
                    sched_store.record_run,
                    sched.id,
                    status="skipped",
                    summary="Check passed (0 tokens)",
                )
                return True
            prompt_text = (
                f"[Scheduled Run: {sched.name} ({sched.schedule_text})]\n"
                f"{prompt_body}\n\n"
                "Keep your final reply concise so it works well as a short notification summary."
            )
        else:
            prompt_text = (
                f"[Scheduled Run: {sched.name} ({sched.schedule_text})]\n"
                f"{sched.prompt}\n\n"
                "Keep your final reply concise so it works well as a short notification summary."
            )

        def _on_done() -> None:
            try:
                summary = _extract_last_assistant_summary(ws.runtime.messages)
                sched_store.record_run(sched.id, status="ok", summary=summary)
                if cfg.push_notifications:
                    ps = self._ctx.push_store()
                    if ps.subscription_count() > 0:
                        ps.send_async(
                            {
                                "title": f"{cfg.name} · {sched.name}",
                                "body": summary,
                                "url": f"/?session={session_id}",
                                "tag": f"quartz-bot-sched-{bot_store.bot_id}-{sched.id}",
                            }
                        )
            except Exception:
                logger.warning("BotScheduler post-run hook failed for %s", sched.id, exc_info=True)
            finally:
                with contextlib.suppress(Exception):
                    restore_bot()
                self._running_ids.discard(run_key)

        try:
            await ws.start_turn_async(prompt_text, [], on_done=_on_done)
            return True
        except Exception as exc:
            with contextlib.suppress(Exception):
                restore_bot()
            self._running_ids.discard(run_key)
            err_msg = _compact_push_body(f"Failed to start scheduled run: {exc}", max_length=160)
            await asyncio.to_thread(
                sched_store.record_run,
                sched.id,
                status="error",
                summary=err_msg,
            )
            return False

    async def _run_check_script(self, ws: Any, sched: BotSchedule) -> tuple[str, str | None]:
        """Execute a schedule's Python check script in the bot's kernel."""
        marker = f"__QUARTZ_TRIGGER_{uuid.uuid4().hex}__"
        wrapped = _wrap_check_script(sched.script, marker)
        try:
            res = await ws.runtime.kernel.exec_cell(wrapped, timeout=_SCRIPT_TIMEOUT_S)
        except Exception as exc:
            return (
                "error",
                f"The scheduled check script for '{sched.name}' crashed before completing:\n"
                f"{exc}\n\n"
                f"Script:\n```python\n{sched.script}\n```\n\n"
                "Diagnose the failure and suggest or apply a fix.",
            )

        if not res.ok:
            details = res.format_for_model()
            return (
                "error",
                f"The scheduled check script for '{sched.name}' failed with an error:\n"
                f"{details}\n\n"
                f"Script:\n```python\n{sched.script}\n```\n\n"
                "Diagnose the failure and suggest or apply a fix.",
            )

        triggers = _parse_triggered_prompts(res.stdout, marker)
        if not triggers:
            return ("skip", None)

        joined = "\n\n".join(triggers)
        if sched.prompt.strip():
            return ("trigger", f"{sched.prompt.strip()}\n\n{joined}")
        return ("trigger", joined)
