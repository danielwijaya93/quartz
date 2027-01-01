"""Cron expression parser and host-side recurring scheduler for Quartz."""

from __future__ import annotations

import calendar
import dataclasses
import datetime
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "CronSchedule",
    "HostCronManager",
    "IntervalSchedule",
    "Schedule",
    "describe_schedule",
    "parse_cron_command_arg",
    "parse_schedule",
]

_MAX_FINISHED_CACHE = 64

_CRON_ALIASES: dict[str, str] = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}

_MONTH_NAMES: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

_DOW_NAMES: dict[str, int] = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}

_INTERVAL_RE = re.compile(
    r"^\s*(?:(in)\s+)?(\d+(?:\.\d+)?)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)\s*$",
    re.IGNORECASE,
)

_UNIT_SECONDS: dict[str, float] = {
    "s": 1.0,
    "sec": 1.0,
    "secs": 1.0,
    "second": 1.0,
    "seconds": 1.0,
    "m": 60.0,
    "min": 60.0,
    "mins": 60.0,
    "minute": 60.0,
    "minutes": 60.0,
    "h": 3600.0,
    "hr": 3600.0,
    "hrs": 3600.0,
    "hour": 3600.0,
    "hours": 3600.0,
    "d": 86400.0,
    "day": 86400.0,
    "days": 86400.0,
}

_MIN_INTERVAL_S = 0.05


def _parse_atom(token: str, lo: int, hi: int, names: dict[str, int] | None, *, wrap_seven: bool) -> int:
    low = token.strip().lower()
    if names and low in names:
        val = names[low]
    else:
        if not low.isdigit():
            raise ValueError(f"Invalid cron value: {token!r}")
        val = int(low)
    if wrap_seven and val == 7:
        val = 0
    if val < lo or val > hi:
        raise ValueError(f"Cron value {token!r} out of range {lo}..{hi}")
    return val


def _parse_field_part(
    part: str,
    lo: int,
    hi: int,
    *,
    names: dict[str, int] | None,
    wrap_seven: bool,
) -> set[int]:
    """Parse one comma-separated cron item (``*``, ``*/n``, ``a``, ``a-b``, ``a-b/n``)."""
    if "/" in part:
        base, step_raw = part.split("/", 1)
        if not step_raw.isdigit() or int(step_raw) <= 0:
            raise ValueError(f"Invalid cron step in {part!r}")
        step = int(step_raw)
    else:
        base, step = part, 1

    if base == "*":
        return set(range(lo, hi + 1, step))

    if "-" not in base:
        val = _parse_atom(base, lo, hi, names, wrap_seven=wrap_seven)
        return set(range(val, hi + 1, step)) if "/" in part else {val}

    a_raw, b_raw = base.split("-", 1)
    start = _parse_atom(a_raw, lo, hi, names, wrap_seven=False)
    end = _parse_atom(b_raw, lo, hi, names, wrap_seven=False)
    if wrap_seven and end == 7:
        if start == 7:
            return {0}
        if start <= 6:
            out = set(range(start, 7, step))
            if (7 - start) % step == 0:
                out.add(0)
            return out
    if wrap_seven and start == 7:
        start = 0
    if start > end:
        raise ValueError(f"Cron range start > end in {part!r}")
    return set(range(start, end + 1, step))


def _parse_field(
    raw: str,
    lo: int,
    hi: int,
    *,
    names: dict[str, int] | None = None,
    wrap_seven: bool = False,
) -> tuple[frozenset[int], bool]:
    """Parse one cron field. Returns ``(allowed_values, is_restricted)``."""
    text = raw.strip()
    if not text:
        raise ValueError("Empty cron field")
    is_wildcard = text == "*"
    values: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Empty list item in cron field {raw!r}")
        values.update(_parse_field_part(part, lo, hi, names=names, wrap_seven=wrap_seven))

    if not values:
        raise ValueError(f"Cron field {raw!r} matched no values")
    return frozenset(values), not is_wildcard


@dataclasses.dataclass(frozen=True, slots=True)
class CronSchedule:
    """Parsed 5-field cron expression (minute, hour, day-of-month, month, day-of-week)."""

    raw: str
    minutes: frozenset[int]
    hours: frozenset[int]
    doms: frozenset[int]
    months: frozenset[int]
    dows: frozenset[int]
    dom_restricted: bool
    dow_restricted: bool

    def _day_matches(self, dt: datetime.datetime) -> bool:
        cron_dow = (dt.weekday() + 1) % 7
        dom_ok = dt.day in self.doms
        dow_ok = cron_dow in self.dows
        if self.dom_restricted and self.dow_restricted:
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def next_after(self, after: datetime.datetime) -> datetime.datetime:
        """Return the earliest matching datetime strictly after *after* (at 1-minute resolution)."""
        aware = after.tzinfo is not None
        cur = after.replace(tzinfo=None, second=0, microsecond=0) + datetime.timedelta(minutes=1)
        max_year = cur.year + 4
        sorted_months = sorted(self.months)
        sorted_hours = sorted(self.hours)
        sorted_minutes = sorted(self.minutes)

        while cur.year <= max_year:
            if cur.month not in self.months:
                nxt_m = next((m for m in sorted_months if m > cur.month), None)
                if nxt_m is not None:
                    cur = cur.replace(month=nxt_m, day=1, hour=0, minute=0)
                else:
                    cur = cur.replace(year=cur.year + 1, month=sorted_months[0], day=1, hour=0, minute=0)
                continue

            if not self._day_matches(cur):
                days_in_month = calendar.monthrange(cur.year, cur.month)[1]
                if cur.day < days_in_month:
                    cur = cur.replace(day=cur.day + 1, hour=0, minute=0)
                elif cur.month < 12:
                    cur = cur.replace(month=cur.month + 1, day=1, hour=0, minute=0)
                else:
                    cur = cur.replace(year=cur.year + 1, month=1, day=1, hour=0, minute=0)
                continue

            if cur.hour not in self.hours:
                nxt_h = next((h for h in sorted_hours if h > cur.hour), None)
                if nxt_h is not None:
                    cur = cur.replace(hour=nxt_h, minute=0)
                else:
                    cur = (cur + datetime.timedelta(days=1)).replace(hour=0, minute=0)
                continue

            if cur.minute not in self.minutes:
                nxt_min = next((m for m in sorted_minutes if m > cur.minute), None)
                if nxt_min is not None:
                    cur = cur.replace(minute=nxt_min)
                else:
                    cur = (cur + datetime.timedelta(hours=1)).replace(minute=0)
                continue

            return cur.astimezone() if aware else cur

        raise ValueError(f"Cron expression {self.raw!r} does not match any date within 4 years")


@dataclasses.dataclass(frozen=True, slots=True)
class IntervalSchedule:
    """Fixed-interval (or one-shot ``in <duration>``) schedule parsed from shorthands like ``30s``, ``10m``, ``in 5m``."""

    raw: str
    seconds: float
    one_shot: bool = False

    def next_after(self, after: datetime.datetime) -> datetime.datetime:
        return after + datetime.timedelta(seconds=self.seconds)


type Schedule = CronSchedule | IntervalSchedule


def parse_schedule(raw: str) -> Schedule:
    """Parse a 5-field cron expression, ``@alias``, or interval shorthand (``30s``, ``10m``, ``2h``)."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("Schedule cannot be empty")

    if m := _INTERVAL_RE.match(text):
        one_shot = bool(m.group(1))
        amount = float(m.group(2))
        unit = m.group(3).lower()
        seconds = amount * _UNIT_SECONDS[unit]
        if seconds < _MIN_INTERVAL_S:
            raise ValueError(f"Interval must be at least {_MIN_INTERVAL_S}s (got {text!r})")
        return IntervalSchedule(raw=text, seconds=seconds, one_shot=one_shot)

    expanded = _CRON_ALIASES.get(text.lower(), text)
    fields = expanded.split()
    if len(fields) != 5:
        raise ValueError(
            f"Expected 5-field cron expression (e.g. '*/10 * * * *') or interval (e.g. '10m'), got {text!r}"
        )

    minutes, _ = _parse_field(fields[0], 0, 59)
    hours, _ = _parse_field(fields[1], 0, 23)
    doms, dom_restricted = _parse_field(fields[2], 1, 31)
    months, _ = _parse_field(fields[3], 1, 12, names=_MONTH_NAMES)
    dows, dow_restricted = _parse_field(fields[4], 0, 6, names=_DOW_NAMES, wrap_seven=True)
    sched = CronSchedule(
        raw=" ".join(fields),
        minutes=minutes,
        hours=hours,
        doms=doms,
        months=months,
        dows=dows,
        dom_restricted=dom_restricted,
        dow_restricted=dow_restricted,
    )
    # Validate that at least one future date exists (catches impossible dates like Feb 31).
    sched.next_after(datetime.datetime.now().astimezone())
    return sched


def _plural(value: float, singular: str, plural: str, *, prefix: str = "every") -> str:
    if value == 1:
        return f"{prefix} 1 {singular}" if prefix == "in" else f"{prefix} {singular}"
    formatted = f"{int(value)}" if value == int(value) else f"{value:g}"
    return f"{prefix} {formatted} {plural}"


def describe_schedule(raw: str) -> str:
    """Return a concise human-readable description of a cron or interval schedule."""
    text = str(raw or "").strip()
    if m := _INTERVAL_RE.match(text):
        prefix = "in" if m.group(1) else "every"
        amount = float(m.group(2))
        unit = m.group(3).lower()
        if unit.startswith("s"):
            return _plural(amount, "second", "seconds", prefix=prefix)
        if unit.startswith("m"):
            return _plural(amount, "minute", "minutes", prefix=prefix)
        if unit.startswith("h"):
            return _plural(amount, "hour", "hours", prefix=prefix)
        return _plural(amount, "day", "days", prefix=prefix)

    expanded = _CRON_ALIASES.get(text.lower(), text)
    fields = expanded.split()
    if len(fields) != 5:
        return text
    minute, hour, dom, month, dow = fields
    if dom == "*" and month == "*" and dow == "*":
        if hour == "*":
            if minute in ("*", "*/1"):
                return "every minute"
            if minute.startswith("*/") and minute[2:].isdigit():
                return _plural(int(minute[2:]), "minute", "minutes")
        if minute == "0":
            if hour in ("*", "*/1"):
                return "every hour"
            if hour.startswith("*/") and hour[2:].isdigit():
                return _plural(int(hour[2:]), "hour", "hours")
        if minute.isdigit() and hour.isdigit():
            return f"daily at {int(hour):02d}:{int(minute):02d}"
    if dom == "*" and month == "*" and dow in ("1-5", "mon-fri") and minute.isdigit() and hour.isdigit():
        return f"weekdays at {int(hour):02d}:{int(minute):02d}"
    return " ".join(fields)


def parse_cron_command_arg(raw: str) -> tuple[str, str]:
    """Split ``<schedule> <prompt>`` for the ``/schedule`` slash command."""
    text = raw.strip()
    if not text:
        raise ValueError("Missing schedule and prompt")
    tokens = text.split()
    if len(tokens) >= 3 and tokens[0].lower() == "in" and _INTERVAL_RE.match(tokens[1]):
        parts = text.split(None, 2)
        sched = f"in {parts[1]}"
        prompt = parts[2].strip() if len(parts) > 2 else ""
        if not prompt:
            raise ValueError("Missing prompt after one-shot delay")
        parse_schedule(sched)
        return sched, prompt

    if len(tokens) >= 2 and (_INTERVAL_RE.match(tokens[0]) or tokens[0].lower() in _CRON_ALIASES):
        sched = tokens[0]
        prompt = text[len(sched) :].strip()
        if not prompt:
            raise ValueError("Missing prompt after schedule")
        parse_schedule(sched)
        return sched, prompt

    if len(tokens) >= 6:
        candidate = " ".join(tokens[:5])
        parse_schedule(candidate)
        # Re-split with maxsplit=5 so internal whitespace in the prompt is preserved.
        parts = text.split(None, 5)
        prompt = parts[5].strip() if len(parts) > 5 else ""
        if not prompt:
            raise ValueError("Missing prompt after 5-field cron expression")
        return candidate, prompt

    raise ValueError(
        "Expected '<5-field cron> <prompt>' (e.g. '*/10 * * * * Check progress'), "
        "'<interval> <prompt>' (e.g. '10m Check progress'), or 'in <duration> <prompt>'"
    )


@dataclasses.dataclass
class _CronJob:
    id: str
    schedule_raw: str
    parsed: Schedule
    description: str
    prompt: str
    max_runs: int | None
    created_at: float
    runs: int = 0
    last_run_at: float | None = None
    next_run_at: float | None = None
    next_run_dt: datetime.datetime | None = None
    status: str = "running"  # "running" | "done" | "cancelled"
    timer: threading.Timer | None = None

    def to_job_info(self, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        info: dict[str, Any] = {
            "pid": self.id,
            "id": self.id,
            "kind": "cron",
            "status": self.status,
            "command": self.prompt,
            "prompt": self.prompt,
            "schedule": self.schedule_raw,
            "description": self.description,
            "runs": self.runs,
            "max_runs": self.max_runs,
            "started_at": self.created_at,
            "elapsed_s": max(0.0, ts - self.created_at),
            "next_run_at": self.next_run_at,
            "last_run_at": self.last_run_at,
        }
        if self.next_run_at is not None:
            info["next_run"] = (
                datetime.datetime.fromtimestamp(self.next_run_at).astimezone().isoformat(timespec="seconds")
            )
        return info


class HostCronManager:
    """Host-side scheduler for recurring and one-shot cron prompts."""

    def __init__(
        self,
        *,
        on_bg_update: Callable[[], None] | None = None,
        on_event: Callable[[dict[str, Any]], None],
        persist_file: Path | None = None,
    ) -> None:
        self._on_bg_update = on_bg_update
        self._on_event = on_event
        self._lock = threading.RLock()
        self._jobs: dict[str, _CronJob] = {}
        self._finished: OrderedDict[str, _CronJob] = OrderedDict()
        self._counter = 0
        self._closed = False
        # Optional durable store (one JSON file per session). When set, running
        # jobs are saved on every mutation and can be re-armed on load, so cron
        # schedules survive host-process death. `reset()`/`close_all()` do not
        # erase the file; explicit cancel/cancel_all do (via _save_locked).
        self._persist_file: Path | None = persist_file

    def set_persist_file(self, persist_file: Path | None, *, load: bool = False) -> None:
        """Attach (or detach) the durable store; optionally load persisted jobs."""
        with self._lock:
            self._persist_file = persist_file
        if load and persist_file is not None:
            self.load_persisted()

    def _save_locked(self) -> None:
        """Persist running jobs atomically. Caller must hold ``self._lock``."""
        if self._persist_file is None:
            return
        payload = {
            "version": 1,
            "jobs": [
                {
                    "id": job.id,
                    "schedule": job.schedule_raw,
                    "prompt": job.prompt,
                    "max_runs": job.max_runs,
                    "runs": job.runs,
                    "created_at": job.created_at,
                    "next_run_at": job.next_run_at,
                }
                for job in self._jobs.values()
                if job.status == "running"
            ],
        }
        try:
            self._persist_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._persist_file.with_suffix(self._persist_file.suffix + ".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, self._persist_file)
        except Exception:
            logger.debug("Cron persist save failed for %s", self._persist_file, exc_info=True)

    def _arm_at_locked(self, job: _CronJob, when_ts: float, now_ts: float) -> None:
        delay = max(0.01, when_ts - now_ts)
        job.next_run_dt = datetime.datetime.fromtimestamp(when_ts).astimezone()
        job.next_run_at = when_ts
        timer = threading.Timer(delay, self._fire, args=(job.id,))
        timer.daemon = True
        job.timer = timer
        timer.start()

    def load_persisted(self) -> int:
        """Re-arm jobs from the persist file. Overdue jobs fire once, now.

        Recurring schedules coalesce missed occurrences into a single fire on
        load; after firing, ``_fire`` re-arms from the schedule as usual.
        Returns the number of jobs loaded.
        """
        if self._persist_file is None:
            return 0
        try:
            raw = json.loads(self._persist_file.read_text(encoding="utf-8"))
        except Exception:
            logger.debug("Cron persist load failed for %s", self._persist_file, exc_info=True)
            return 0
        entries = raw.get("jobs") if isinstance(raw, dict) else None
        if not isinstance(entries, list):
            return 0
        now_ts = time.time()
        now_dt = datetime.datetime.now().astimezone()
        loaded = 0
        with self._lock:
            if self._closed:
                return 0
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                job_id = str(entry.get("id") or "").strip()
                schedule_raw = str(entry.get("schedule") or "").strip()
                prompt = str(entry.get("prompt") or "").strip()
                if not job_id or not schedule_raw or not prompt or job_id in self._jobs:
                    continue
                max_runs = entry.get("max_runs")
                if isinstance(max_runs, bool) or not (max_runs is None or isinstance(max_runs, int)):
                    continue
                runs = entry.get("runs")
                runs = runs if isinstance(runs, int) and not isinstance(runs, bool) and runs >= 0 else 0
                if max_runs is not None and runs >= max_runs:
                    continue
                try:
                    parsed = parse_schedule(schedule_raw)
                except Exception:
                    logger.debug("Skipping unparsable persisted cron job %s", job_id, exc_info=True)
                    continue
                created_at = entry.get("created_at")
                job = _CronJob(
                    id=job_id,
                    schedule_raw=parsed.raw,
                    parsed=parsed,
                    description=describe_schedule(parsed.raw),
                    prompt=prompt,
                    max_runs=max_runs,
                    created_at=float(created_at) if isinstance(created_at, (int, float)) else now_ts,
                    runs=runs,
                )
                self._jobs[job_id] = job
                suffix = job_id.rsplit("-", 1)[-1]
                if suffix.isdigit():
                    self._counter = max(self._counter, int(suffix))
                next_run_at = entry.get("next_run_at")
                if isinstance(next_run_at, (int, float)) and not isinstance(next_run_at, bool):
                    self._arm_at_locked(job, float(next_run_at), now_ts)
                else:
                    self._arm_timer_locked(job, now_dt)
                loaded += 1
            if loaded:
                self._save_locked()
        if loaded:
            self._notify_bg_update()
        return loaded

    def _notify_bg_update(self) -> None:
        if self._on_bg_update is not None:
            self._on_bg_update()

    def _arm_timer_locked(
        self,
        job: _CronJob,
        base_dt: datetime.datetime,
        now_dt: datetime.datetime | None = None,
    ) -> None:
        ref_now = now_dt if now_dt is not None else base_dt
        next_dt = job.parsed.next_after(base_dt)
        delay = max(0.01, (next_dt - ref_now).total_seconds())
        job.next_run_dt = next_dt
        job.next_run_at = next_dt.timestamp()
        timer = threading.Timer(delay, self._fire, args=(job.id,))
        timer.daemon = True
        job.timer = timer
        timer.start()

    def _archive_locked(self, job: _CronJob) -> None:
        self._finished[job.id] = job
        self._finished.move_to_end(job.id)
        while len(self._finished) > _MAX_FINISHED_CACHE:
            self._finished.popitem(last=False)

    def add(
        self,
        schedule: str,
        prompt: str,
        *,
        max_runs: int | None = None,
        once: bool = False,
    ) -> dict[str, Any]:
        """Register a new cron job and arm its first timer."""
        parsed = parse_schedule(schedule)
        cleaned_prompt = str(prompt or "").strip()
        if not cleaned_prompt:
            raise ValueError("Cron prompt cannot be empty")
        if max_runs is None and (once or (isinstance(parsed, IntervalSchedule) and parsed.one_shot)):
            max_runs = 1
        if max_runs is not None and (isinstance(max_runs, bool) or not isinstance(max_runs, int) or max_runs < 1):
            raise ValueError("max_runs must be a positive integer or None")

        now_dt = datetime.datetime.now().astimezone()
        with self._lock:
            if self._closed:
                raise RuntimeError("Cron manager is closed")
            self._counter += 1
            job_id = f"cron-{self._counter}"
            job = _CronJob(
                id=job_id,
                schedule_raw=parsed.raw,
                parsed=parsed,
                description=describe_schedule(parsed.raw),
                prompt=cleaned_prompt,
                max_runs=max_runs,
                created_at=now_dt.timestamp(),
            )
            self._jobs[job_id] = job
            self._arm_timer_locked(job, now_dt)
            self._save_locked()
            info = job.to_job_info(now_dt.timestamp())

        self._notify_bg_update()
        return info

    def _fire(self, job_id: str) -> None:
        now_dt = datetime.datetime.now().astimezone()
        now_ts = now_dt.timestamp()
        event_payload: dict[str, Any] | None = None
        with self._lock:
            if self._closed:
                return
            job = self._jobs.get(job_id)
            if job is None or job.status != "running":
                return
            job.runs += 1
            job.last_run_at = now_ts
            job.timer = None

            finished = job.max_runs is not None and job.runs >= job.max_runs
            if finished:
                self._jobs.pop(job_id, None)
                job.status = "done"
                job.next_run_at = None
                job.next_run_dt = None
                self._archive_locked(job)
            else:
                base_dt = max(now_dt, job.next_run_dt) if job.next_run_dt is not None else now_dt
                self._arm_timer_locked(job, base_dt, now_dt=now_dt)

            self._save_locked()
            event_payload = {
                "type": "event",
                "event": "cron_fire",
                "id": job.id,
                "schedule": job.schedule_raw,
                "description": job.description,
                "prompt": job.prompt,
                "runs": job.runs,
                "max_runs": job.max_runs,
                "fired_at": now_dt.isoformat(timespec="seconds"),
            }

        if event_payload is not None:
            self._on_event(event_payload)
            self._notify_bg_update()

    def cancel(self, job_id: str) -> bool:
        """Cancel an active cron job by ID. Return True if it was running."""
        key = str(job_id or "").strip()
        with self._lock:
            job = self._jobs.pop(key, None)
            if job is None:
                return False
            if job.timer is not None:
                job.timer.cancel()
                job.timer = None
            job.status = "cancelled"
            job.next_run_at = None
            job.next_run_dt = None
            self._archive_locked(job)
            self._save_locked()
        self._notify_bg_update()
        return True

    def cancel_all(self) -> int:
        """Cancel all active cron jobs and return how many were cancelled."""
        with self._lock:
            jobs = list(self._jobs.values())
            self._jobs.clear()
            for job in jobs:
                if job.timer is not None:
                    job.timer.cancel()
                    job.timer = None
                job.status = "cancelled"
                job.next_run_at = None
                job.next_run_dt = None
                self._archive_locked(job)
            self._save_locked()
        if jobs:
            self._notify_bg_update()
        return len(jobs)

    def running_count(self) -> int:
        with self._lock:
            return len(self._jobs)

    def running_jobs(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            return [job.to_job_info(now) for job in self._jobs.values()]

    def finished_jobs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            items = [job.to_job_info(now) for job in reversed(self._finished.values())]
        return items[: max(0, limit)]

    def list_jobs(self) -> list[dict[str, Any]]:
        return self.running_jobs()

    def describe_job_output(self, job_id: str) -> tuple[bool, str]:
        """Return ``(found, details_text)`` for a running or recently finished cron job."""
        key = str(job_id or "").strip()
        with self._lock:
            job = self._jobs.get(key) or self._finished.get(key)
            if job is None:
                return False, ""
            runs_str = f"{job.runs}/{job.max_runs}" if job.max_runs is not None else str(job.runs)
            lines = [
                f"Schedule: {job.schedule_raw} ({job.description})",
                f"Runs:     {runs_str}",
            ]
            if job.next_run_at is not None:
                nxt = datetime.datetime.fromtimestamp(job.next_run_at).astimezone().strftime("%Y-%m-%d %H:%M:%S")
                lines.append(f"Next run: {nxt}")
            if job.last_run_at is not None:
                last = datetime.datetime.fromtimestamp(job.last_run_at).astimezone().strftime("%Y-%m-%d %H:%M:%S")
                lines.append(f"Last run: {last}")
            lines.append("")
            lines.append("Prompt:")
            lines.append(job.prompt)
            return True, "\n".join(lines)

    def reset(self) -> None:
        """Cancel all active timers without closing the manager (used on kernel restart).

        Deliberately does not erase the persist file: persisted jobs reload on
        the next ``load_persisted()`` (e.g. session load after a restart).
        """
        with self._lock:
            for job in self._jobs.values():
                if job.timer is not None:
                    job.timer.cancel()
                    job.timer = None
            self._jobs.clear()
            self._finished.clear()
        self._notify_bg_update()

    def reopen(self) -> None:
        """Allow scheduling again after a close/restart cycle."""
        with self._lock:
            self._closed = False

    def close_all(self) -> None:
        """Permanently shut down the scheduler and cancel every timer."""
        with self._lock:
            self._closed = True
            for job in self._jobs.values():
                if job.timer is not None:
                    job.timer.cancel()
                    job.timer = None
            self._jobs.clear()
