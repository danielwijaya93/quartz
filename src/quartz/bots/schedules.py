"""Plain-English schedule parsing, next-run calculation, and persistent bot schedules."""

from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from quartz.bots.store import default_bot_dir

__all__ = [
    "BotSchedule",
    "BotScheduleStore",
    "compute_next_run",
    "create_bot_schedule",
    "delete_bot_schedule",
    "list_bot_schedules",
    "parse_schedule",
    "toggle_bot_schedule",
]

_DOW_MAP: dict[str, int] = {
    "sun": 0, "sunday": 0,
    "mon": 1, "monday": 1,
    "tue": 2, "tues": 2, "tuesday": 2,
    "wed": 3, "wednesday": 3,
    "thu": 4, "thur": 4, "thurs": 4, "thursday": 4,
    "fri": 5, "friday": 5,
    "sat": 6, "saturday": 6,
}

_TIME_RE = re.compile(r"(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", re.IGNORECASE)
_CRON_FIELD_RE = re.compile(r"^[0-9*,/-]+$")


def _parse_time_of_day(text: str, *, default_hour: int = 9, default_minute: int = 0) -> tuple[int, int]:
    """Extract (hour, minute) in 24h time from a natural-language snippet."""
    low = text.lower()
    if "midnight" in low:
        return 0, 0
    if "noon" in low:
        return 12, 0
    m = _TIME_RE.search(low)
    if not m:
        if "evening" in low:
            return 18, 0
        if "afternoon" in low:
            return 14, 0
        if "night" in low:
            return 21, 0
        return default_hour, default_minute
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    ampm = (m.group(3) or "").lower()
    if minute < 0 or minute > 59:
        raise ValueError(f"Invalid minute in schedule: {text!r}")
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if hour < 0 or hour > 23:
        raise ValueError(f"Invalid hour in schedule: {text!r}")
    return hour, minute


def _validate_cron_expr(expr: str) -> str:
    parts = expr.split()
    if len(parts) != 5 or not all(_CRON_FIELD_RE.match(p) for p in parts):
        raise ValueError(f"Invalid cron expression: {expr!r}")
    # Verify each field parses into non-empty integer sets
    _expand_cron_field(parts[0], 0, 59)
    _expand_cron_field(parts[1], 0, 23)
    _expand_cron_field(parts[2], 1, 31)
    _expand_cron_field(parts[3], 1, 12)
    _expand_cron_field(parts[4], 0, 7)
    return " ".join(parts)


def parse_schedule(text: str) -> str:
    """Convert plain-English schedule text or a 5-field cron string into normalized cron."""
    raw = " ".join((text or "").strip().split())
    if not raw:
        raise ValueError("Schedule cannot be empty (e.g. 'every weekday at 9am' or 'every 30 minutes').")
    if len(raw.split()) == 5 and all(_CRON_FIELD_RE.match(p) for p in raw.split()):
        return _validate_cron_expr(raw)

    low = raw.lower()
    if low in {"heartbeat", "every half hour"}:
        return "*/30 * * * *"
    if low in {"hourly", "every hour", "every 1 hour", "every 1h"}:
        return "0 * * * *"
    if low in {"daily", "every day", "every morning"}:
        return "0 9 * * *"
    if low in {"every evening"}:
        return "0 18 * * *"
    if low in {"weekdays", "every weekday"}:
        return "0 9 * * 1-5"
    if low in {"weekends", "every weekend"}:
        return "0 10 * * 0,6"

    # Interval patterns: "every 15 minutes", "every 30m", "every 2 hours", "every 2h"
    m_min = re.fullmatch(r"every\s+(\d+)\s*(?:m|min|mins|minute|minutes)", low)
    if m_min:
        n = int(m_min.group(1))
        if n < 1 or n > 59:
            raise ValueError("Minute interval must be between 1 and 59.")
        return f"*/{n} * * * *"

    m_hr = re.fullmatch(r"every\s+(\d+)\s*(?:h|hr|hrs|hour|hours)", low)
    if m_hr:
        n = int(m_hr.group(1))
        if n < 1 or n > 23:
            raise ValueError("Hour interval must be between 1 and 23.")
        return f"0 */{n} * * *"

    # Weekday / weekend / daily with time
    if "weekday" in low:
        h, m = _parse_time_of_day(low, default_hour=9)
        return f"{m} {h} * * 1-5"
    if "weekend" in low:
        h, m = _parse_time_of_day(low, default_hour=10)
        return f"{m} {h} * * 0,6"

    # Specific day(s) of week: "every monday at 9am", "every mon, wed, fri at 10:30am"
    found_days: list[int] = []
    for token in re.findall(r"[a-z]+", low):
        if token in _DOW_MAP and _DOW_MAP[token] not in found_days:
            found_days.append(_DOW_MAP[token])
    if found_days:
        h, m = _parse_time_of_day(low, default_hour=9)
        dow_str = ",".join(str(d) for d in sorted(found_days))
        return f"{m} {h} * * {dow_str}"

    if any(k in low for k in ("every day", "daily", "every morning", "every evening", "every night", "at ")):
        h, m = _parse_time_of_day(low, default_hour=9)
        return f"{m} {h} * * *"

    raise ValueError(
        f"Could not understand schedule {text!r}. Try 'every 30 minutes', "
        "'every weekday at 9am', 'daily at 18:30', 'every monday at 10am', or a 5-field cron."
    )


def _expand_cron_field(field: str, min_val: int, max_val: int) -> set[int]:
    values: set[int] = set()
    for part in field.split(","):
        step = 1
        base = part
        if "/" in part:
            base, step_str = part.split("/", 1)
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"Invalid cron step in {field!r}")
        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            s_str, e_str = base.split("-", 1)
            start, end = int(s_str), int(e_str)
        else:
            start = end = int(base)
        if start < min_val or end > max_val or start > end:
            raise ValueError(f"Cron value out of range in {field!r}")
        for v in range(start, end + 1, step):
            values.add(v)
    if not values:
        raise ValueError(f"Empty cron field: {field!r}")
    return values


def compute_next_run(cron: str, after: _dt.datetime | None = None) -> _dt.datetime:
    """Compute the next local datetime strictly after ``after`` matching 5-field ``cron``."""
    parts = _validate_cron_expr(cron).split()
    minutes = _expand_cron_field(parts[0], 0, 59)
    hours = _expand_cron_field(parts[1], 0, 23)
    doms = _expand_cron_field(parts[2], 1, 31)
    months = _expand_cron_field(parts[3], 1, 12)
    raw_dows = _expand_cron_field(parts[4], 0, 7)
    dows = {0 if d == 7 else d for d in raw_dows}

    base = after or _dt.datetime.now().astimezone()
    cur = base.replace(second=0, microsecond=0) + _dt.timedelta(minutes=1)
    limit = cur + _dt.timedelta(days=366)

    while cur <= limit:
        if cur.month not in months:
            next_month = cur.month + 1
            next_year = cur.year + (1 if next_month > 12 else 0)
            cur = cur.replace(year=next_year, month=((next_month - 1) % 12) + 1, day=1, hour=0, minute=0)
            continue
        # Python weekday(): Mon=0..Sun=6 -> cron dow: Sun=0, Mon=1..Sat=6
        cron_dow = (cur.weekday() + 1) % 7
        if cur.day not in doms or cron_dow not in dows:
            cur = (cur + _dt.timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cur.hour not in hours:
            cur = (cur + _dt.timedelta(hours=1)).replace(minute=0)
            continue
        if cur.minute not in minutes:
            cur = cur + _dt.timedelta(minutes=1)
            continue
        return cur
    raise ValueError(f"No matching run time found within 1 year for cron {cron!r}")


@dataclasses.dataclass
class BotSchedule:
    """One recurring proactive bot schedule or heartbeat."""

    id: str
    name: str
    schedule_text: str
    cron: str
    prompt: str = ""
    script: str = ""
    enabled: bool = True
    created_at: float = dataclasses.field(default_factory=time.time)
    last_run_at: float | None = None
    last_status: str | None = None
    last_summary: str | None = None
    next_run_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "scheduleText": self.schedule_text,
            "cron": self.cron,
            "prompt": self.prompt,
            "script": self.script,
            "enabled": self.enabled,
            "createdAt": self.created_at,
            "lastRunAt": self.last_run_at,
            "lastStatus": self.last_status,
            "lastSummary": self.last_summary,
            "nextRunAt": self.next_run_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BotSchedule:
        return cls(
            id=str(raw.get("id") or f"sched-{uuid.uuid4().hex[:8]}"),
            name=str(raw.get("name") or "Scheduled Check").strip(),
            schedule_text=str(raw.get("scheduleText") or raw.get("schedule_text") or "").strip(),
            cron=str(raw.get("cron") or "0 9 * * *").strip(),
            prompt=str(raw.get("prompt") or "").strip(),
            script=str(raw.get("script") or "").strip(),
            enabled=bool(raw.get("enabled", True)),
            created_at=float(raw.get("createdAt") or raw.get("created_at") or time.time()),
            last_run_at=float(raw["lastRunAt"]) if raw.get("lastRunAt") is not None else None,
            last_status=str(raw["lastStatus"]) if isinstance(raw.get("lastStatus"), str) else None,
            last_summary=str(raw["lastSummary"]) if isinstance(raw.get("lastSummary"), str) else None,
            next_run_at=float(raw["nextRunAt"]) if raw.get("nextRunAt") is not None else None,
        )


class BotScheduleStore:
    """Manages persistent bot schedules in ``~/.quartz/bot/schedules.json``."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or default_bot_dir()).resolve()

    @property
    def path(self) -> Path:
        return self.root / "schedules.json"

    def list_schedules(self) -> list[BotSchedule]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(raw, list):
            return []
        return [BotSchedule.from_dict(item) for item in raw if isinstance(item, dict)]

    def _save_all(self, items: list[BotSchedule]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps([item.to_dict() for item in items], indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

    def get(self, schedule_id: str) -> BotSchedule | None:
        for item in self.list_schedules():
            if item.id == schedule_id:
                return item
        return None

    def create(
        self,
        *,
        name: str,
        schedule_text: str,
        prompt: str = "",
        script: str = "",
        enabled: bool = True,
    ) -> BotSchedule:
        clean_name = name.strip()
        clean_prompt = prompt.strip()
        clean_script = script.strip()
        if not clean_name:
            raise ValueError("Schedule name cannot be empty.")
        if not clean_prompt and not clean_script:
            raise ValueError("Schedule must have a prompt or a Python check script.")
        cron = parse_schedule(schedule_text)
        next_dt = compute_next_run(cron) if enabled else None
        item = BotSchedule(
            id=f"sched-{uuid.uuid4().hex[:8]}",
            name=clean_name,
            schedule_text=schedule_text.strip(),
            cron=cron,
            prompt=clean_prompt,
            script=clean_script,
            enabled=enabled,
            next_run_at=next_dt.timestamp() if next_dt else None,
        )
        items = self.list_schedules()
        items.append(item)
        self._save_all(items)
        return item

    def update(
        self,
        schedule_id: str,
        *,
        name: str | None = None,
        schedule_text: str | None = None,
        prompt: str | None = None,
        script: str | None = None,
        enabled: bool | None = None,
    ) -> BotSchedule:
        items = self.list_schedules()
        for idx, item in enumerate(items):
            if item.id != schedule_id:
                continue
            if name is not None:
                clean_name = name.strip()
                if not clean_name:
                    raise ValueError("Schedule name cannot be empty.")
                item.name = clean_name
            if prompt is not None:
                item.prompt = prompt.strip()
            if script is not None:
                item.script = script.strip()
            if not item.prompt and not item.script:
                raise ValueError("Schedule must have a prompt or a Python check script.")
            if schedule_text is not None:
                item.cron = parse_schedule(schedule_text)
                item.schedule_text = schedule_text.strip()
            if enabled is not None:
                item.enabled = enabled
            if item.enabled:
                if schedule_text is not None or enabled is True or item.next_run_at is None:
                    item.next_run_at = compute_next_run(item.cron).timestamp()
            else:
                item.next_run_at = None
            items[idx] = item
            self._save_all(items)
            return item
        raise KeyError(f"Schedule {schedule_id} not found")

    def record_run(
        self,
        schedule_id: str,
        *,
        status: str,
        summary: str | None = None,
        run_at: float | None = None,
        advance_next: bool = False,
    ) -> BotSchedule | None:
        items = self.list_schedules()
        for idx, item in enumerate(items):
            if item.id != schedule_id:
                continue
            ts = run_at if run_at is not None else time.time()
            item.last_run_at = ts
            item.last_status = status
            if summary is not None:
                item.last_summary = summary
            if advance_next:
                item.next_run_at = compute_next_run(item.cron).timestamp() if item.enabled else None
            items[idx] = item
            self._save_all(items)
            return item
        return None

    def delete(self, schedule_id: str) -> bool:
        items = self.list_schedules()
        kept = [item for item in items if item.id != schedule_id]
        if len(kept) == len(items):
            return False
        self._save_all(kept)
        return True


def list_bot_schedules() -> list[dict[str, Any]]:
    """List all configured Quartz Bot schedules."""
    return [s.to_dict() for s in BotScheduleStore().list_schedules()]


def create_bot_schedule(
    name: str,
    schedule: str,
    prompt: str = "",
    *,
    script: str = "",
    enabled: bool = True,
) -> dict[str, Any]:
    """Create a recurring Quartz Bot schedule using plain English (e.g. 'every weekday at 9am').

    Pass ``script`` for a zero-token Python check script that calls ``trigger(prompt)`` only when
    LLM attention is needed.
    """
    return BotScheduleStore().create(
        name=name, schedule_text=schedule, prompt=prompt, script=script, enabled=enabled
    ).to_dict()


def toggle_bot_schedule(schedule_id: str, enabled: bool) -> dict[str, Any]:
    """Pause or resume a Quartz Bot schedule by ID."""
    return BotScheduleStore().update(schedule_id, enabled=enabled).to_dict()


def delete_bot_schedule(schedule_id: str) -> bool:
    """Delete a Quartz Bot schedule by ID."""
    return BotScheduleStore().delete(schedule_id)
