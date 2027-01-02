"""Interactive slash-command screens for NativeDock: /settings, /jobs, /mcp."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import inspect
import shlex
import textwrap
import time
from typing import TYPE_CHECKING, Any, Literal

from rich.text import Text

from quartz.core.background import (
    all_bash_jobs,
    job_kind_tag,
    kill_bash_job,
    read_bash_output,
    read_bash_tail,
    running_bash_jobs,
)
from quartz.core.cell_summary import describe_job_label
from quartz.core.commands import CommandResult, cmd_mcp
from quartz.core.commands.mcp_cmds import list_mcp_servers, save_mcp_server
from quartz.core.commands.settings_cmds import cmd_settings
from quartz.core.prompt import list_global_agents_profiles
from quartz.core.providers_service import load_model_config
from quartz.settings import DEFAULT_THEME, load_settings
from quartz.tui.native_editor import TextBuffer
from quartz.tui.native_keys import InputEvent, KeyEvent
from quartz.tui.native_modals import NativeModal, _chevron_rows, _modal_frame
from quartz.tui.palette import (
    active_palette,
    native_theme_names,
    palette_for_name,
    set_active_palette,
    uses_terminal_palette,
)
from quartz.tui.render import _fmt_stopwatch

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

SettingKind = Literal["theme", "agents", "bool", "int", "action", "picker"]

#: Dismissal result meaning "the user activated Default Model": the terminal
#: handler then runs the provider \u2192 model \u2192 effort picker and reopens this screen.
DEFAULT_MODEL_SENTINEL = "__default_model__"


@dataclasses.dataclass(frozen=True)
class _SettingItem:
    key: str
    label: str
    description: str
    kind: SettingKind
    presets: tuple[int, ...] = ()


_ITEMS: tuple[_SettingItem, ...] = (
    _SettingItem("theme", "Theme", "Color theme for the dock and transcript.", "theme"),
    _SettingItem(
        "agents", "Agents Profile", "Global ~/.quartz/AGENTS.md profile (default, AGENTS.<name>.md, or off).", "agents"
    ),
    _SettingItem(
        "notifications", "Notifications", "Send desktop/terminal notifications when a turn or job finishes.", "bool"
    ),
    _SettingItem(
        "reserve",
        "Reserve Tokens",
        "Tokens held back before auto-compaction triggers.",
        "int",
        (1024, 2048, 4096, 8192, 16384, 32768, 65536),
    ),
    _SettingItem(
        "keep",
        "Keep Recent Tokens",
        "Approximate token budget of recent turns preserved verbatim.",
        "int",
        (4096, 8192, 16000, 32000, 64000, 128000),
    ),
    _SettingItem(
        "progress",
        "Progress Every N Calls",
        "Emit a brief progress update every N ipython calls (0 disables).",
        "int",
        (0, 1, 2, 3, 5, 10, 20),
    ),
    _SettingItem(
        "default_model",
        "Default Model",
        "Provider, model, and effort new sessions start with. Opens the model picker.",
        "picker",
    ),
    _SettingItem("reset", "Reset Defaults", "Restore all settings to their default values.", "action"),
)


def _step_preset(current: int, presets: tuple[int, ...], delta: int) -> int:
    if not presets:
        return current
    if current in presets:
        return presets[(presets.index(current) + delta) % len(presets)]
    if delta > 0:
        return next((v for v in presets if v > current), presets[0])
    return next((v for v in reversed(presets) if v < current), presets[-1])


class NativeSettingsScreen(NativeModal):
    """Flat searchable /settings screen; edits persist immediately via cmd_settings."""

    def __init__(self, rt: AgentRuntime) -> None:
        super().__init__()
        self._title = "Settings"
        self._rt = rt
        self._search = TextBuffer("", multiline=False)
        self._edit = TextBuffer("", multiline=False)
        self._editing_key: str | None = None
        self._visible: list[_SettingItem] = list(_ITEMS)
        self._cursor = 0
        self._status = ""
        self._status_error = False
        self._settings_cache: Any = None
        self._model_cfg_cache: dict[str, Any] | None = None

    def _get_settings(self) -> Any:
        if self._settings_cache is None:
            self._settings_cache = load_settings()
        return self._settings_cache

    def _get_model_config(self) -> dict[str, Any]:
        if self._model_cfg_cache is None:
            self._model_cfg_cache = load_model_config()
        return self._model_cfg_cache

    def _invalidate_caches(self) -> None:
        self._settings_cache = None
        self._model_cfg_cache = None

    def _refilter(self) -> None:
        q = self._search.text.strip().lower()
        if q:
            self._visible = [
                item for item in _ITEMS if q in item.label.lower() or q in item.description.lower() or q in item.key
            ]
        else:
            self._visible = list(_ITEMS)
        self._cursor = min(self._cursor, max(0, len(self._visible) - 1))

    def _int_value(self, key: str) -> int:
        attr = {"reserve": "compact_reserve_tokens", "keep": "keep_recent_tokens", "progress": "progress_every"}[key]
        return int(getattr(self._rt, attr, 0))

    def _current_value(self, item: _SettingItem, settings: Any = None) -> str:
        if settings is None:
            settings = self._get_settings()
        if item.key == "theme":
            name = getattr(self._host, "_theme_name", None) or settings.theme or DEFAULT_THEME
            return f"{name} (terminal)" if uses_terminal_palette(name) else name
        if item.key == "agents":
            return settings.agents_profile or "default"
        if item.kind == "bool":
            return "on" if bool(getattr(self._rt, "notifications", settings.notifications)) else "off"
        if item.kind == "int":
            return str(self._int_value(item.key))
        if item.kind == "picker":
            cfg = self._get_model_config()
            if cfg.get("provider") and cfg.get("model"):
                effort = cfg.get("effort")
                return f"{cfg['provider']} / {cfg['model']}" + (f" \u00b7 {effort}" if effort else "")
            return "(auto)"
        return "Restore defaults"

    def _apply_cmd(self, arg: str) -> None:
        res = cmd_settings(self._rt, arg)
        self._invalidate_caches()
        if isinstance(res, CommandResult):
            self._status = res.message or res.body
            self._status_error = res.kind == "error"

    def _step_item(self, item: _SettingItem, delta: int) -> None:
        settings = self._get_settings()
        if item.kind == "theme":
            names = native_theme_names()
            cur = getattr(self._host, "_theme_name", None) or settings.theme or DEFAULT_THEME
            idx = (names.index(cur) + delta) % len(names) if cur in names else 0
            nxt = names[idx]
            self._apply_cmd(f"theme {nxt}")
            set_active_palette(palette_for_name(nxt))
            if self._host is not None and hasattr(self._host, "apply_theme"):
                self._host.apply_theme(nxt)
        elif item.kind == "agents":
            profiles = ["default", *list_global_agents_profiles(), "off"]
            cur = settings.agents_profile or "default"
            idx = (profiles.index(cur) + delta) % len(profiles) if cur in profiles else 0
            self._apply_cmd(f"agents {profiles[idx]}")
        elif item.kind == "bool":
            current = bool(getattr(self._rt, "notifications", settings.notifications))
            self._apply_cmd(f"{item.key} {'off' if current else 'on'}")
        elif item.kind == "int":
            cur_val = int(self._current_value(item))
            nxt_val = _step_preset(cur_val, item.presets, delta)
            self._apply_cmd(f"{item.key} {nxt_val}")
        elif item.kind == "picker":
            self.dismiss(DEFAULT_MODEL_SENTINEL)

    def handle_event(self, event: InputEvent) -> None:
        if self._editing_key is not None:
            self._handle_edit_event(event)
            return
        if isinstance(event, KeyEvent):
            if event.key == "ctrl+c":
                self.dismiss(None)
                return
            if event.key == "escape":
                if self._search.text:
                    self._search.clear()
                    self._refilter()
                else:
                    self.dismiss(None)
                return
            if self._visible and event.key in ("up", "ctrl+p"):
                self._cursor = (self._cursor - 1) % len(self._visible)
                return
            if self._visible and event.key in ("down", "ctrl+n"):
                self._cursor = (self._cursor + 1) % len(self._visible)
                return
            if self._visible and event.key in ("tab", "shift+tab"):
                self._step_item(self._visible[self._cursor], -1 if event.key == "shift+tab" else 1)
                return
            if self._visible and event.key in ("left", "right") and not self._search.text:
                self._step_item(self._visible[self._cursor], -1 if event.key == "left" else 1)
                return
            if self._visible and event.key == "enter":
                item = self._visible[self._cursor]
                if item.kind == "action":
                    self._apply_cmd("reset")
                    if self._host is not None and hasattr(self._host, "apply_theme"):
                        self._host.apply_theme(DEFAULT_THEME)
                elif item.kind == "int":
                    self._editing_key = item.key
                    self._edit.load_text(self._current_value(item))
                else:
                    self._step_item(item, 1)
                return
        if self._search.handle_edit_event(event):
            self._refilter()

    def _handle_edit_event(self, event: InputEvent) -> None:
        if isinstance(event, KeyEvent):
            if event.key in ("escape", "ctrl+c"):
                self._editing_key = None
                return
            if event.key == "enter":
                key = self._editing_key
                self._editing_key = None
                if key:
                    self._apply_cmd(f"{key} {self._edit.text.strip()}")
                return
        self._edit.handle_edit_event(event)

    def render(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        inner_w = max(12, width - 4)
        prefix = "Search: "
        s_ed = self._search.render(max(8, inner_w - len(prefix)))
        search_line = Text()
        search_line.append(prefix, style="dim")
        search_line.append_text(s_ed.lines[0])
        body: list[Text] = [search_line, Text("")]
        settings = self._get_settings()
        rows = [(item.label, self._current_value(item, settings=settings)) for item in self._visible]
        body.extend(_chevron_rows(rows, self._cursor, empty_text="No matching settings."))
        cursor_pos = (0, len(prefix) + s_ed.cursor[1])
        if self._visible:
            body.append(Text(""))
            body.append(Text(self._visible[self._cursor].description, style="dim"))
        if self._editing_key is not None:
            e_prefix = f"Set {self._editing_key}: "
            e_ed = self._edit.render(max(8, inner_w - len(e_prefix)))
            edit_line = Text()
            edit_line.append(e_prefix, style=active_palette().accent)
            edit_line.append_text(e_ed.lines[0])
            body.append(Text(""))
            body.append(edit_line)
            cursor_pos = (len(body) - 1, len(e_prefix) + e_ed.cursor[1])
        if self._status:
            body.append(Text(""))
            body.append(Text(self._status, style=active_palette().error if self._status_error else "dim"))
        hint = (
            "Keyboard: enter Save  esc Cancel"
            if self._editing_key is not None
            else "Keyboard: ↑/↓ Navigate  ←/→ Change  enter Select  esc Clear Search/Exit"
        )
        return _modal_frame(self._title, body, hint, width, cursor_in_body=cursor_pos)


def _job_status(job: dict[str, Any]) -> str:
    raw = str(job.get("status") or "").strip().lower()
    if raw in ("running", "done", "failed", "timed_out", "cancelled"):
        return raw
    if job.get("timed_out"):
        return "timed_out"
    exit_code = job.get("exit_code")
    if exit_code is not None:
        return "done" if int(exit_code) == 0 else "failed"
    return "running"


def _job_status_badge(job: dict[str, Any]) -> tuple[str, str]:
    """Return ``(label, rich_style)`` for a job's status."""
    status = _job_status(job)
    if status == "running":
        return "● running", "yellow"
    if status == "done":
        if job.get("kind") == "cron":
            return "✓ completed", "green"
        return "✓ exited (0)", "green"
    if status == "cancelled":
        return "✗ cancelled", "yellow"
    if status == "timed_out":
        return "⏱ timed out", "yellow"
    code = job.get("exit_code")
    suffix = f" ({code})" if code is not None else ""
    return f"✗ exited{suffix}", "red"


def _job_list_detail(job: dict[str, Any]) -> str:
    if job.get("kind") == "cron":
        status = _job_status(job)
        if status == "running":
            next_ts = job.get("next_run_at")
            if isinstance(next_ts, (int, float)) and not isinstance(next_ts, bool):
                fmt = "%H:%M:%S" if (next_ts - time.time()) < 60 else "%H:%M"
                return f"next {datetime.datetime.fromtimestamp(next_ts).astimezone().strftime(fmt)}"
            return "running"
        runs = int(job.get("runs", 0) or 0)
        return f"{status} · {runs} run{'s' if runs != 1 else ''}"
    elapsed = _fmt_stopwatch(float(job.get("elapsed_s", job.get("duration", 0.0)) or 0.0))
    status = _job_status(job)
    if status == "running":
        return elapsed
    if status == "timed_out":
        return f"timeout · {elapsed}"
    code = job.get("exit_code")
    if code is not None:
        return f"exit {code} · {elapsed}"
    return f"{status} · {elapsed}"


def _job_type_label(job: dict[str, Any]) -> str:
    raw = str(job.get("kind") or "bash").strip() or "bash"
    if raw == "cron":
        desc = str(job.get("description") or job.get("schedule") or "").strip()
        return f"cron ({desc})" if desc else "cron"
    return "detached" if raw == "bash-detached" else raw


def _format_started_at(raw: Any) -> str:
    try:
        ts = float(raw)
    except TypeError, ValueError:
        return ""
    if ts <= 0:
        return ""
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _wrap_text_lines(text: str, width: int) -> list[str]:
    """Wrap *text* into physical lines of at most *width* characters, preserving blanks."""
    limit = max(12, width)
    out: list[str] = []
    for raw_line in text.splitlines() or [""]:
        if not raw_line:
            out.append("")
            continue
        wrapped = textwrap.wrap(
            raw_line,
            width=limit,
            replace_whitespace=False,
            drop_whitespace=False,
            break_long_words=True,
            break_on_hyphens=False,
        )
        out.extend(wrapped or [""])
    return out


class NativeActivityScreen(NativeModal):
    """Two-level inline Activity dashboard: job list + scrollable Task Details."""

    _detail_pid: int | str | None = None
    _detail_job: dict[str, Any] | None = None
    _detail_output: str = ""
    _scroll: int = 0
    _follow: bool = True
    _last_total_lines: int = 0

    def __init__(self, rt: AgentRuntime, *, interval: float = 0.5) -> None:
        super().__init__()
        self._title = "Activity"
        self._rt = rt
        self._interval = interval
        self._last_poll = 0.0
        self._jobs: list[dict[str, Any]] = []
        self._cursor = 0
        self._tail_lines: list[str] = []
        self._status = ""
        # Detail view state
        self._detail_pid: int | str | None = None
        self._detail_job: dict[str, Any] | None = None
        self._detail_output: str = ""
        self._scroll = 0
        self._follow = True
        self._last_total_lines = 0
        self._refresh()

    def _viewport_height(self) -> int:
        term_h = int(getattr(self._host, "terminal_height", 0) or 0)
        if term_h > 0:
            return max(8, min(28, term_h - 10))
        return 18

    @staticmethod
    def _job_id(job: dict[str, Any]) -> int | str:
        raw = job.get("pid", 0)
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
        text = str(raw)
        return int(text) if text.isdigit() else text

    def _find_job(self, pid: int | str, jobs: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        pool = self._jobs if jobs is None else jobs
        target = str(pid)
        for job in pool:
            if str(job.get("pid", "")) == target:
                return job
        return None

    def _refresh(self) -> None:
        self._last_poll = time.monotonic()
        self._jobs = running_bash_jobs(self._rt)
        if self._detail_pid is not None:
            found = self._find_job(self._detail_pid)
            if found is None:
                found = self._find_job(self._detail_pid, all_bash_jobs(self._rt))
            if found is not None:
                self._detail_job = found
            self._detail_output = read_bash_output(self._rt, self._detail_pid, 2000)
            return
        if not self._jobs:
            self._cursor = 0
            self._tail_lines = []
            return
        self._cursor = min(self._cursor, len(self._jobs) - 1)
        job_id = self._job_id(self._jobs[self._cursor])
        body = read_bash_tail(self._rt, job_id, 200)
        self._tail_lines = body.splitlines()[-5:] if body else ["(no output yet)"]

    def _open_detail(self, job: dict[str, Any]) -> None:
        job_id = self._job_id(job)
        self._detail_pid = job_id
        self._detail_job = dict(job)
        self._status = ""
        self._follow = _job_status(job) == "running"
        self._scroll = 0
        self._refresh()

    def _close_detail(self) -> None:
        self._detail_pid = None
        self._detail_job = None
        self._detail_output = ""
        self._scroll = 0
        self._status = ""
        self._refresh()

    def on_tick(self) -> bool:
        if time.monotonic() - self._last_poll >= self._interval:
            self._refresh()
            return True
        return False

    def _kill_job(self, job: dict[str, Any]) -> None:
        job_id = self._job_id(job)
        is_cron = job.get("kind") == "cron"
        if _job_status(job) != "running":
            self._status = (
                f"Cron {job_id} is already finished." if is_cron else f"Job pid {job_id} is already finished."
            )
            return
        killed = kill_bash_job(self._rt, job_id)
        if is_cron:
            self._status = f"Cancelled {job_id}" if killed else f"Cron {job_id} is no longer active."
        else:
            self._status = f"Killed pid {job_id}" if killed else f"Job pid {job_id} is no longer running."
        self._refresh()

    def handle_event(self, event: InputEvent) -> None:
        if not isinstance(event, KeyEvent):
            return
        if self._detail_pid is not None:
            self._handle_detail_key(event.key)
            return
        if event.key in ("escape", "ctrl+c", "q"):
            self.dismiss(None)
            return
        if not self._jobs:
            return
        if event.key in ("up", "ctrl+p"):
            self._cursor = (self._cursor - 1) % len(self._jobs)
            self._status = ""
            self._refresh()
        elif event.key in ("down", "ctrl+n"):
            self._cursor = (self._cursor + 1) % len(self._jobs)
            self._status = ""
            self._refresh()
        elif event.key in ("enter", "right"):
            self._open_detail(self._jobs[self._cursor])
        elif event.key == "k":
            self._kill_job(self._jobs[self._cursor])

    def _scroll_to(self, target: int, max_scroll: int, *, follow_at_bottom: bool) -> None:
        self._scroll = max(0, min(max_scroll, target))
        is_running = self._detail_job is not None and _job_status(self._detail_job) == "running"
        self._follow = follow_at_bottom and self._scroll >= max_scroll and is_running

    def _handle_detail_key(self, key: str) -> None:
        if key == "ctrl+c":
            self.dismiss(None)
            return
        if key in ("escape", "left", "backspace", "q"):
            self._close_detail()
            return
        vh = self._viewport_height()
        max_scroll = max(0, self._last_total_lines - vh)
        page = max(1, vh - 2)
        if key in ("up", "ctrl+p"):
            self._scroll_to(self._scroll - 1, max_scroll, follow_at_bottom=False)
            return
        if key in ("down", "ctrl+n"):
            self._scroll_to(self._scroll + 1, max_scroll, follow_at_bottom=True)
            return
        if key in ("pageup", "ctrl+u"):
            self._scroll_to(self._scroll - page, max_scroll, follow_at_bottom=False)
            return
        if key in ("pagedown", "ctrl+d"):
            self._scroll_to(self._scroll + page, max_scroll, follow_at_bottom=True)
            return
        if key in ("home", "ctrl+home", "g"):
            self._scroll_to(0, max_scroll, follow_at_bottom=False)
            return
        if key in ("end", "ctrl+end", "G", "f"):
            self._scroll = max_scroll
            self._follow = True
            return
        if key == "k" and self._detail_job is not None:
            self._kill_job(self._detail_job)

    def _build_detail_lines(self, job: dict[str, Any], content_width: int) -> list[Text]:
        lines: list[Text] = []
        is_cron = job.get("kind") == "cron"
        command = str(job.get("command") or "").strip() or ("(no prompt)" if is_cron else "(unknown command)")
        cmd_lines = command.splitlines()
        first_wrapped = _wrap_text_lines(cmd_lines[0], max(12, content_width - 9))
        t0 = Text("Prompt:  " if is_cron else "Command: ", style="cyan")
        t0.append(first_wrapped[0])
        lines.append(t0)
        for cont in first_wrapped[1:]:
            lines.append(Text(f"         {cont}"))
        for extra in cmd_lines[1:]:
            for wrapped in _wrap_text_lines(extra, content_width):
                lines.append(Text(wrapped))

        badge, badge_style = _job_status_badge(job)
        status_line = Text("Status:  ", style="cyan")
        status_line.append(badge, style=badge_style)
        lines.append(status_line)

        type_line = Text("Type:    ", style="cyan")
        type_line.append(_job_type_label(job))
        lines.append(type_line)

        pid_line = Text("ID:      " if is_cron else "PID:     ", style="cyan")
        pid_line.append(str(job.get("pid", "?")))
        lines.append(pid_line)

        started_str = _format_started_at(job.get("started_at"))
        elapsed_str = _fmt_stopwatch(float(job.get("elapsed_s", job.get("duration", 0.0)) or 0.0))
        if started_str:
            started_line = Text("Started: ", style="cyan")
            started_line.append(f"{started_str} ({elapsed_str})")
            lines.append(started_line)
        else:
            elapsed_line = Text("Elapsed: ", style="cyan")
            elapsed_line.append(elapsed_str)
            lines.append(elapsed_line)

        cwd = str(job.get("cwd") or "").strip()
        if cwd:
            for idx, part in enumerate(_wrap_text_lines(cwd, max(12, content_width - 9))):
                if idx == 0:
                    cwd_line = Text("Cwd:     ", style="cyan")
                    cwd_line.append(part, style="dim")
                else:
                    cwd_line = Text(f"         {part}", style="dim")
                lines.append(cwd_line)

        lines.append(Text(""))
        lines.append(Text("─" * max(1, min(content_width, 60)), style="dim"))
        lines.append(Text("Output", style="bold"))
        lines.append(Text(""))

        if self._detail_output:
            for out_line in _wrap_text_lines(self._detail_output, content_width):
                lines.append(Text(out_line))
        else:
            lines.append(Text("(no output yet)", style="dim"))
        return lines

    def _render_detail(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        job = self._detail_job or {"pid": self._detail_pid, "command": ""}
        content_width = max(20, width - 4)
        job_sig = (
            job.get("pid"),
            job.get("kind"),
            job.get("command"),
            job.get("status"),
            job.get("exit_code"),
            job.get("timed_out"),
            job.get("started_at"),
            job.get("cwd"),
        )
        output_text = self._detail_output
        out_len = len(output_text)
        output_sig = (
            (out_len, hash(output_text))
            if out_len <= 256
            else (out_len, hash(output_text[:64]), hash(output_text[-256:]))
        )
        cache_key = (self._detail_pid, job_sig, output_sig, content_width)
        cached = getattr(self, "_detail_lines_cache", None)
        if cached is not None and cached[0] == cache_key:
            all_lines = cached[1]
        else:
            all_lines = self._build_detail_lines(job, content_width)
            self._detail_lines_cache = (cache_key, all_lines)
        total = len(all_lines)
        self._last_total_lines = total
        vh = self._viewport_height()
        max_scroll = max(0, total - vh)
        if self._follow:
            self._scroll = max_scroll
        else:
            self._scroll = max(0, min(self._scroll, max_scroll))
        end = min(total, self._scroll + vh)
        visible = list(all_lines[self._scroll : end])

        start_num = self._scroll + 1 if total else 0
        pos_text = f"({start_num}-{end} of {total} lines"
        if self._follow and _job_status(job) == "running" and total > vh:
            pos_text += " · following"
        pos_text += ")"
        visible.append(Text(""))
        visible.append(Text(pos_text, style="dim"))
        if self._status:
            visible.append(Text(self._status, style="dim"))

        is_running = _job_status(job) == "running"
        hint = (
            "↑/↓ scroll · pgup/pgdn page · ctrl+home/end top/bottom · k kill · esc back"
            if is_running
            else "↑/↓ scroll · pgup/pgdn page · ctrl+home/end top/bottom · esc back"
        )
        return _modal_frame("Task Details", visible, hint, width)

    def render(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        if self._detail_pid is not None:
            return self._render_detail(width)

        title = f"{self._title} ({len(self._jobs)} running)" if self._jobs else self._title

        rows: list[tuple[str, str]] = []
        for job in self._jobs:
            if job.get("kind") == "cron":
                desc = str(job.get("description") or job.get("schedule") or "cron")
                prompt_preview = " ".join(str(job.get("command", "")).split())
                if len(prompt_preview) > 36:
                    prompt_preview = prompt_preview[:35].rstrip() + "…"
                label = f"{desc} — {prompt_preview}" if prompt_preview else desc
                rows.append(
                    (
                        f"● {job_kind_tag('cron'):<11}{job.get('pid', '?')!s:<7}{label}",
                        _job_list_detail(job),
                    )
                )
                continue
            rows.append(
                (
                    f"● {job_kind_tag(job.get('kind')):<11}{job.get('pid', '?')!s:<7}"
                    f"{describe_job_label(str(job.get('command', '')))}",
                    _job_list_detail(job),
                )
            )
        body = _chevron_rows(rows, self._cursor, empty_text="No running background jobs.", max_visible=8)
        if self._tail_lines:
            body.append(Text("─" * max(1, min(width - 4, 60)), style="dim"))
            content_w = max(20, width - 4)
            for line in self._tail_lines:
                trimmed = line[: content_w - 1] + "…" if len(line) > content_w else line
                body.append(Text(trimmed, style="dim"))
        if self._status:
            body.append(Text(""))
            body.append(Text(self._status, style="dim"))
        return _modal_frame(
            title,
            body,
            "Keyboard: ↑/↓ Navigate  enter Details  k Kill  esc Close",
            width,
        )


class NativeMcpScreen(NativeModal):
    """Flat inline MCP server screen: list, toggle, add, remove, all on/off."""

    def __init__(self, rt: AgentRuntime) -> None:
        super().__init__()
        self._title = "MCP Servers"
        self._rt = rt
        self._servers: list[tuple[str, bool, str]] = []
        self._cursor = 0
        self._status = ""
        self._adding = False
        self._add_active = 0
        self._add_transport_idx = 0
        self._add_fields = [
            TextBuffer("", multiline=False, placeholder="server name"),
            TextBuffer("", multiline=False, placeholder="command or https://..."),
            TextBuffer("", multiline=False, placeholder="optional KEY=VALUE"),
        ]
        self._reload_list()

    def _reload_list(self) -> None:
        raw = list_mcp_servers()
        self._servers = []
        for name, spec in raw.items():
            enabled = spec.get("enabled", True) is not False
            transport = str(spec.get("transport", "http" if "url" in spec else "stdio"))
            detail = f"{'enabled' if enabled else 'disabled'} ({transport})"
            self._servers.append((name, enabled, detail))
        self._cursor = min(self._cursor, max(0, len(self._servers) - 1))

    def _run_mcp_cmd(self, arg: str) -> None:
        async def _apply() -> None:
            raw = cmd_mcp(self._rt, arg)
            res = await raw if inspect.isawaitable(raw) else raw
            if isinstance(res, CommandResult):
                self._status = res.message or res.body
            self._reload_list()
            if self._host is not None and hasattr(self._host, "_schedule_paint"):
                self._host._schedule_paint()

        loop = getattr(self._host, "_loop", None)
        if not (isinstance(loop, asyncio.AbstractEventLoop) and loop.is_running()):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
        if isinstance(loop, asyncio.AbstractEventLoop) and loop.is_running():
            task = loop.create_task(_apply())
            tasks = getattr(self._host, "_tasks", None)
            if isinstance(tasks, set):
                tasks.add(task)
                task.add_done_callback(tasks.discard)
            else:
                bg = getattr(self, "_bg_tasks", None)
                if bg is None:
                    bg = set()
                    self._bg_tasks = bg
                bg.add(task)
                task.add_done_callback(bg.discard)
        else:
            asyncio.run(_apply())

    def handle_event(self, event: InputEvent) -> None:
        if self._adding:
            self._handle_add_event(event)
            return
        if not isinstance(event, KeyEvent):
            return
        key = event.key
        if key in ("escape", "ctrl+c"):
            self.dismiss(None)
            return
        if key == "a":
            self._start_add()
            return
        if key == "e":
            self._run_mcp_cmd("enable --all")
            return
        if key == "x":
            self._run_mcp_cmd("disable --all")
            return
        if not self._servers:
            return
        self._handle_list_key(key)

    def _start_add(self) -> None:
        self._adding = True
        self._add_active = 0
        self._add_transport_idx = 0
        for buf in self._add_fields:
            buf.clear()
        self._status = ""

    def _handle_list_key(self, key: str) -> None:
        n = len(self._servers)
        if key in ("up", "ctrl+p"):
            self._cursor = (self._cursor - 1) % n
        elif key in ("down", "ctrl+n"):
            self._cursor = (self._cursor + 1) % n
        elif key in ("left", "right", "enter"):
            name, enabled, _ = self._servers[self._cursor]
            self._run_mcp_cmd(f"{'disable' if enabled else 'enable'} {name}")
        elif key == "d":
            self._run_mcp_cmd(f"remove {self._servers[self._cursor][0]}")

    def _handle_add_event(self, event: InputEvent) -> None:
        if isinstance(event, KeyEvent):
            if event.key in ("escape", "ctrl+c"):
                self._adding = False
                return
            if event.key in ("up", "shift+tab"):
                self._add_active = (self._add_active - 1) % 4
                return
            if event.key in ("down", "tab"):
                self._add_active = (self._add_active + 1) % 4
                return
            if self._add_active == 1 and event.key in ("left", "right"):
                self._add_transport_idx = 1 - self._add_transport_idx
                return
            if event.key == "enter":
                if self._add_active < 3:
                    self._add_active += 1
                    return
                self._save_new_server()
                return
        field_map = {0: 0, 2: 1, 3: 2}
        if self._add_active in field_map:
            self._add_fields[field_map[self._add_active]].handle_edit_event(event)

    def _save_new_server(self) -> None:
        name = self._add_fields[0].text.strip()
        target = self._add_fields[1].text.strip()
        kv_raw = self._add_fields[2].text.strip()
        transport = ("stdio", "http")[self._add_transport_idx]
        if not name or not target:
            self._status = "Name and target are required."
            return
        spec: dict[str, Any] = {"transport": transport}
        if transport == "stdio":
            try:
                parts = shlex.split(target)
            except ValueError as exc:
                self._status = f"Invalid command: {exc}"
                return
            if not parts:
                self._status = "Command cannot be empty."
                return
            spec["command"] = parts[0]
            spec["args"] = parts[1:]
        else:
            spec["url"] = target
        if kv_raw and "=" in kv_raw:
            k, v = kv_raw.split("=", 1)
            bucket = "env" if transport == "stdio" else "headers"
            spec[bucket] = {k.strip(): v.strip()}
        save_mcp_server(name, spec)
        self._adding = False
        self._status = f"Added MCP server '{name}'."
        self._reload_list()
        self._reload_runtime_mcp_async()

    def _reload_runtime_mcp_async(self) -> None:
        from quartz.core.commands.mcp_cmds import areload_runtime_mcp

        async def _reload() -> None:
            await areload_runtime_mcp(self._rt)
            if self._host is not None and hasattr(self._host, "_schedule_paint"):
                self._host._schedule_paint()

        loop = getattr(self._host, "_loop", None)
        if isinstance(loop, asyncio.AbstractEventLoop) and loop.is_running():
            task = loop.create_task(_reload())
            tasks = getattr(self._host, "_tasks", None)
            if isinstance(tasks, set):
                tasks.add(task)
                task.add_done_callback(tasks.discard)

    def render(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        if self._adding:
            return self._render_add(width)
        rows = [(name, detail) for name, _en, detail in self._servers]
        body = _chevron_rows(rows, self._cursor, empty_text="No MCP servers configured.")
        if self._status:
            body.append(Text(""))
            body.append(Text(self._status, style="dim"))
        return _modal_frame(
            self._title,
            body,
            "Keyboard: ↑/↓ Navigate  ←/→/enter Toggle  a Add  d Remove  e/x All on/off  esc Close",
            width,
        )

    def _render_add(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        inner_w = max(12, width - 4)
        pal = active_palette()
        transport = ("stdio", "http")[self._add_transport_idx]
        labels = ["Name", "Transport", "Command" if transport == "stdio" else "URL", "Env/Header"]
        body: list[Text] = []
        cursor_pos: tuple[int, int] | None = None
        field_map = {0: 0, 2: 1, 3: 2}
        for idx, lbl in enumerate(labels):
            sel = idx == self._add_active
            prefix = f"{'> ' if sel else '  '}{lbl:<12}"
            line = Text()
            line.append(prefix, style=pal.accent if sel else "")
            if idx == 1:
                line.append(f"< {transport} >", style=pal.accent if sel else "")
            else:
                ed = self._add_fields[field_map[idx]].render(max(8, inner_w - len(prefix)))
                line.append_text(ed.lines[0])
                if sel:
                    cursor_pos = (idx, len(prefix) + ed.cursor[1])
            body.append(line)
        if self._status:
            body.append(Text(""))
            body.append(Text(self._status, style=pal.error))
        return _modal_frame(
            "Add MCP server",
            body,
            "Keyboard: ↑/↓/tab Field  ←/→ Transport  enter Save  esc Cancel",
            width,
            cursor_in_body=cursor_pos,
        )


class NativeTurnInspectorModal(NativeModal):
    """Scrollable inspector for executed ipython cells (Ctrl+O) without restarting in --verbose."""

    def __init__(self, rt: Any) -> None:
        super().__init__()
        self._rt = rt
        self._scroll = 0
        self._last_total = 0
        self._lines_cache: tuple[tuple[int, int, int], list[Text]] | None = None

    def _viewport_height(self) -> int:
        from quartz.tui.native_terminal import terminal_size

        _, rows = terminal_size()
        return max(8, rows - 8)

    def handle_event(self, event: InputEvent) -> None:
        if not isinstance(event, KeyEvent):
            return
        key = event.key
        if key in ("escape", "ctrl+c", "ctrl+o", "q"):
            self.dismiss(None)
            return
        vh = self._viewport_height()
        max_scroll = max(0, self._last_total - vh)
        if key in ("up", "k", "ctrl+p"):
            self._scroll = max(0, self._scroll - 1)
        elif key in ("down", "j", "ctrl+n"):
            self._scroll = min(max_scroll, self._scroll + 1)
        elif key == "pageup":
            self._scroll = max(0, self._scroll - vh)
        elif key == "pagedown":
            self._scroll = min(max_scroll, self._scroll + vh)
        elif key in ("home", "g"):
            self._scroll = 0
        elif key in ("end", "G"):
            self._scroll = max_scroll

    def _build_lines(self, content_width: int) -> list[Text]:
        raw_history = getattr(self._rt, "cell_history", None) or ()
        hist_len = len(raw_history)
        last_cell = raw_history[-1][1] if hist_len else None
        cache_key = (hist_len, id(last_cell), content_width)
        cached = self._lines_cache
        if cached is not None and cached[0] == cache_key:
            return cached[1]
        history = list(raw_history)
        if not history:
            lines = [Text("No executed cells in this session yet.", style="dim")]
            self._lines_cache = (cache_key, lines)
            return lines
        lines = []
        recent = history[-10:]
        start_idx = len(history) - len(recent) + 1
        for offset, (code, cell, duration) in enumerate(recent):
            idx = start_idx + offset
            ok = getattr(cell, "ok", True)
            badge = "ok" if ok else "err"
            header = Text()
            header.append(f"── Cell #{idx} ", style="bold cyan")
            header.append(f"[{badge} · {duration:.2f}s]", style="green" if ok else "red")
            lines.append(header)
            for code_line in _wrap_text_lines(str(code).strip() or "(empty)", content_width):
                lines.append(Text(f"  {code_line}"))
            stdout = str(getattr(cell, "stdout", "") or "").strip()
            stderr = str(getattr(cell, "stderr", "") or "").strip()
            result = getattr(cell, "result", None)
            if stdout:
                lines.append(Text("  stdout:", style="dim"))
                for out_line in _wrap_text_lines(stdout[:2000], max(10, content_width - 4)):
                    lines.append(Text(f"    {out_line}", style="dim"))
            if stderr:
                lines.append(Text("  stderr:", style="red"))
                for err_line in _wrap_text_lines(stderr[:2000], max(10, content_width - 4)):
                    lines.append(Text(f"    {err_line}", style="red"))
            if result is not None:
                lines.append(Text(f"  result: {str(result)[:400]}", style="dim"))
            lines.append(Text(""))
        self._lines_cache = (cache_key, lines)
        return lines

    def render(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        content_width = max(20, width - 4)
        all_lines = self._build_lines(content_width)
        self._last_total = len(all_lines)
        vh = self._viewport_height()
        max_scroll = max(0, self._last_total - vh)
        self._scroll = max(0, min(self._scroll, max_scroll))
        end = min(self._last_total, self._scroll + vh)
        visible = list(all_lines[self._scroll : end])
        pos = f"({self._scroll + 1 if self._last_total else 0}-{end} of {self._last_total} lines)"
        visible.append(Text(pos, style="dim"))
        return _modal_frame(
            "Recent Cell Output (Ctrl+O)",
            visible,
            "Keyboard: ↑/↓/PgUp/PgDn Scroll  g/G Top/Bottom  esc/Ctrl+O Close",
            width,
        )
