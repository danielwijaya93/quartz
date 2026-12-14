"""Interactive slash-command screens for NativeDock: /settings, /jobs, /mcp."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import shlex
import time
from typing import TYPE_CHECKING, Any, Literal

from rich.text import Text

from quartz.core.background import (
    format_job_check_every,
    job_kind_tag,
    kill_bash_job,
    read_bash_tail,
    running_bash_jobs,
)
from quartz.core.cell_summary import describe_job_label
from quartz.core.commands import CommandResult, cmd_mcp
from quartz.core.commands.mcp_cmds import list_mcp_servers, save_mcp_server
from quartz.core.commands.settings_cmds import cmd_settings
from quartz.core.prompt import list_global_agents_profiles
from quartz.core.providers_service import PROVIDERS, load_model_config, policy_efforts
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

SettingKind = Literal["theme", "agents", "bool", "int", "action", "provider", "model", "effort"]


@dataclasses.dataclass(frozen=True)
class _SettingItem:
    key: str
    label: str
    description: str
    kind: SettingKind
    presets: tuple[int, ...] = ()


_ITEMS: tuple[_SettingItem, ...] = (
    _SettingItem("theme", "Theme", "Color theme for the dock and transcript.", "theme"),
    _SettingItem("agents", "Agents Profile", "Global ~/.quartz/AGENTS.md profile (default, AGENTS.<name>.md, or off).", "agents"),
    _SettingItem("notifications", "Notifications", "Send desktop/terminal notifications when a turn or job finishes.", "bool"),
    _SettingItem("efficient", "Efficient Mode", "Surgical-edit prompt instead of aggressive batching. Applies next turn.", "bool"),
    _SettingItem("reserve", "Reserve Tokens", "Tokens held back before auto-compaction triggers.", "int", (1024, 2048, 4096, 8192, 16384, 32768, 65536)),
    _SettingItem("keep", "Keep Recent Tokens", "Approximate token budget of recent turns preserved verbatim.", "int", (4096, 8192, 16000, 32000, 64000, 128000)),
    _SettingItem("progress", "Progress Every N Calls", "Emit a brief progress update every N ipython calls (0 disables).", "int", (0, 1, 2, 3, 5, 10, 20)),
    _SettingItem("provider", "Default Provider", "Provider new sessions start with; the current session is unchanged.", "provider"),
    _SettingItem("model", "Default Model", "Model new sessions start with (enter to type a custom name).", "model"),
    _SettingItem("effort", "Default Effort", "Reasoning effort new sessions start with.", "effort"),
    _SettingItem("reset", "Reset Defaults", "Restore all settings to their default values.", "action"),
)


def _cycle_choice(choices: list[str], current: str, delta: int) -> str | None:
    if not choices:
        return None
    if current in choices:
        return choices[(choices.index(current) + delta) % len(choices)]
    return choices[0] if delta > 0 else choices[-1]


def _seeded_default(rt: AgentRuntime, cfg: dict[str, str]) -> tuple[str, str, str]:
    rt_provider = getattr(rt, "provider_name", "")
    provider = cfg.get("provider") or rt_provider or next(iter(PROVIDERS))
    spec = PROVIDERS.get(provider)
    model = (
        cfg.get("model")
        or (getattr(rt, "model", "") if provider == rt_provider else "")
        or (spec.default_model if spec else getattr(rt, "model", ""))
    )
    effort = (
        cfg.get("effort")
        or (getattr(rt, "effort", "") if provider == rt_provider else "")
        or (spec.default_effort if spec else getattr(rt, "effort", ""))
    )
    return provider, model, effort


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
            settings = load_settings()
        if item.key == "theme":
            name = getattr(self._host, "_theme_name", None) or settings.theme or DEFAULT_THEME
            return f"{name} (terminal)" if uses_terminal_palette(name) else name
        if item.key == "agents":
            return settings.agents_profile or "default"
        if item.kind == "bool":
            attr = "efficient_mode" if item.key == "efficient" else "notifications"
            return "on" if bool(getattr(self._rt, attr, getattr(settings, attr))) else "off"
        if item.kind == "int":
            return str(self._int_value(item.key))
        if item.kind in ("provider", "model", "effort"):
            return load_model_config().get(item.kind) or "(auto)"
        return "Restore defaults"

    def _apply_cmd(self, arg: str) -> None:
        res = cmd_settings(self._rt, arg)
        if isinstance(res, CommandResult):
            self._status = res.message
            self._status_error = res.kind == "error"

    def _step_item(self, item: _SettingItem, delta: int) -> None:
        settings = load_settings()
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
            attr = "efficient_mode" if item.key == "efficient" else "notifications"
            current = bool(getattr(self._rt, attr, getattr(settings, attr)))
            self._apply_cmd(f"{item.key} {'off' if current else 'on'}")
        elif item.kind == "int":
            cur_val = int(self._current_value(item))
            nxt_val = _step_preset(cur_val, item.presets, delta)
            self._apply_cmd(f"{item.key} {nxt_val}")
        elif item.kind in ("provider", "model", "effort"):
            self._step_default_triple(item, delta)

    def _step_default_triple(self, item: _SettingItem, delta: int) -> None:
        cfg = load_model_config()
        if item.kind == "provider":
            base = cfg.get("provider") or getattr(self._rt, "provider_name", "") or next(iter(PROVIDERS))
            nxt = _cycle_choice(list(PROVIDERS), base, delta)
            if nxt:
                self._apply_cmd(f"provider {nxt}")
            return
        provider, model, effort = _seeded_default(self._rt, cfg)
        if item.kind == "model":
            spec = PROVIDERS.get(provider)
            nxt = _cycle_choice(list(spec.models) if spec else [], model, delta)
        else:
            nxt = _cycle_choice(policy_efforts(provider, model) or [effort], effort, delta)
        if nxt:
            self._apply_cmd(f"{item.kind} {nxt}")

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
            if self._visible and event.key in ("left", "right"):
                self._step_item(self._visible[self._cursor], -1 if event.key == "left" else 1)
                return
            if self._visible and event.key == "enter":
                item = self._visible[self._cursor]
                if item.kind == "action":
                    self._apply_cmd("reset")
                    if self._host is not None and hasattr(self._host, "apply_theme"):
                        self._host.apply_theme(DEFAULT_THEME)
                elif item.kind == "int" or item.key == "model":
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
        settings = load_settings()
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


class NativeActivityScreen(NativeModal):
    """Live inline dashboard for background bash jobs + output tail."""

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
        self._refresh()

    def _refresh(self) -> None:
        self._last_poll = time.monotonic()
        self._jobs = running_bash_jobs(self._rt)
        if not self._jobs:
            self._cursor = 0
            self._tail_lines = []
            return
        self._cursor = min(self._cursor, len(self._jobs) - 1)
        pid = int(self._jobs[self._cursor].get("pid", 0))
        body = read_bash_tail(self._rt, pid, 200)
        self._tail_lines = body.splitlines()[-6:] if body else ["(no output yet)"]

    def on_tick(self) -> bool:
        if time.monotonic() - self._last_poll >= self._interval:
            self._refresh()
            return True
        return False

    def handle_event(self, event: InputEvent) -> None:
        if not isinstance(event, KeyEvent):
            return
        if event.key in ("escape", "ctrl+c", "q"):
            self.dismiss(None)
            return
        if not self._jobs:
            return
        if event.key in ("up", "ctrl+p"):
            self._cursor = (self._cursor - 1) % len(self._jobs)
            self._refresh()
        elif event.key in ("down", "ctrl+n"):
            self._cursor = (self._cursor + 1) % len(self._jobs)
            self._refresh()
        elif event.key == "k":
            pid = int(self._jobs[self._cursor].get("pid", 0))
            killed = kill_bash_job(self._rt, pid)
            self._status = f"Killed pid {pid}" if killed else f"Job pid {pid} is no longer running."
            self._refresh()

    def render(self, width: int) -> tuple[list[str], tuple[int, int] | None]:
        rows = []
        for job in self._jobs:
            check_every = format_job_check_every(job)
            suffix = f" · {check_every}" if check_every else ""
            rows.append(
                (
                    f"{job_kind_tag(job.get('kind')):<11}{job.get('pid', '?')!s:<7}"
                    f"{describe_job_label(str(job.get('command', '')))}{suffix}",
                    _fmt_stopwatch(float(job.get("elapsed_s", 0.0) or 0.0)),
                )
            )
        body = _chevron_rows(rows, self._cursor, empty_text="No running background jobs.", max_visible=6)
        if self._tail_lines:
            body.append(Text("─" * max(1, min(width - 4, 60)), style="dim"))
            for line in self._tail_lines:
                body.append(Text(line, style="dim"))
        if self._status:
            body.append(Text(""))
            body.append(Text(self._status, style="dim"))
        return _modal_frame(
            self._title,
            body,
            "Keyboard: ↑/↓ Navigate  k Kill  esc Close",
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
                self._status = res.message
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
            self._run_mcp_cmd("enable-all")
            return
        if key == "x":
            self._run_mcp_cmd("disable-all")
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
            parts = shlex.split(target)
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
