"""Live inline dashboard for background bash jobs and subagent workers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from rich.markup import escape
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import DataTable, RichLog, Static

from quartz.kernel.intent import describe_job_label
from quartz.tui.render import _fmt_stopwatch

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

_HINT = "Keyboard: ↑/↓ Navigate  k Kill  esc Close"
_TAIL_LINES = 200


def tail_body(raw: Any) -> str:
    """Normalise ``bash_tail``: kernels answer ``(ok, text)``, tests may pass text."""
    if isinstance(raw, tuple):
        ok, text = raw if len(raw) == 2 else (False, "")
        return str(text) if ok and text else ""
    return str(raw) if raw else ""


class ActivityScreen(ModalScreen[None]):
    """Flat live table of all running jobs plus the selected job's output tail."""

    BINDINGS: ClassVar[list[Any]] = [
        Binding("escape", "close", "Close", priority=True),
        Binding("q", "close", show=False, priority=True),
        Binding("k", "kill", "Kill job"),
    ]

    DEFAULT_CSS = """
    ActivityScreen {
        align: left top;
        background: ansi_default;
        color: ansi_default;
    }
    ActivityScreen:inline {
        height: auto;
        border: none;
    }
    ActivityScreen #dialog {
        width: 100%;
        height: auto;
        border-top: solid $panel;
        background: ansi_default;
        color: ansi_default;
        padding: 1 2 0 2;
    }
    ActivityScreen #activity-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    ActivityScreen #jobs {
        height: 6;
        background: ansi_default;
    }
    ActivityScreen #tail {
        height: 6;
        border-top: solid $panel;
        background: ansi_default;
    }
    ActivityScreen #activity-status {
        height: auto;
        display: none;
    }
    ActivityScreen #activity-status.visible {
        display: block;
    }
    ActivityScreen #activity-hint {
        color: $text-muted;
    }
    """

    def __init__(self, rt: AgentRuntime, *, interval: float = 0.5) -> None:
        super().__init__()
        self._rt = rt
        self._interval = interval
        self._rows: dict[int, dict[str, Any]] = {}
        self._pids: list[int] = []
        self._tail_pid: int | None = None
        self._tail_body = ""
        self._timer: Any = None

    # -- composition -----------------------------------------------------
    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static("Activity", id="activity-title")
            yield DataTable(id="jobs", cursor_type="row")
            tail = RichLog(id="tail", max_lines=400, wrap=True, markup=False)
            tail.can_focus = False
            yield tail
            yield Static("", id="activity-status")
            yield Static(_HINT, id="activity-hint")

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_column("pid", key="pid", width=8)
        table.add_column("kind", key="kind", width=8)
        table.add_column("what", key="what")
        table.add_column("elapsed", key="elapsed", width=10)
        table.focus()
        self._refresh()
        self._timer = self.set_interval(self._interval, self._refresh)

    def on_unmount(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    # -- data ------------------------------------------------------------
    def _running_jobs(self) -> list[dict[str, Any]]:
        query = getattr(self._rt.kernel, "running_bash_jobs", None)
        try:
            return list(query()) if callable(query) else []
        except Exception:
            return []

    def _table(self) -> DataTable:
        return self.query_one(DataTable)

    def _refresh(self, *, force: bool = False) -> None:
        jobs = self._running_jobs()
        pids = [int(job.get("pid", 0) or 0) for job in jobs]
        table = self._table()
        if force or pids != self._pids:
            table.clear()
            for job, pid in zip(jobs, pids, strict=True):
                kind = "worker" if str(job.get("kind", "bash")) == "subagent" else "bash"
                table.add_row(
                    str(pid),
                    kind,
                    Text(describe_job_label(str(job.get("command", "")))),
                    _fmt_stopwatch(float(job.get("elapsed_s", 0.0) or 0.0)),
                    key=str(pid),
                )
            self._pids = pids
            self._rows = dict(zip(pids, jobs, strict=True))
            if pids:
                table.move_cursor(row=0)
        else:
            for job, pid in zip(jobs, pids, strict=True):
                self._rows[pid] = job
                table.update_cell(str(pid), "elapsed", _fmt_stopwatch(float(job.get("elapsed_s", 0.0) or 0.0)))
        self._update_title()
        self._refresh_tail()

    def _selected_pid(self) -> int | None:
        if not self._pids:
            return None
        row = self._table().cursor_row
        if row < 0 or row >= len(self._pids):
            return None
        return self._pids[row]

    def _update_title(self) -> None:
        count = len(self._pids)
        if not count:
            label = "Activity · nothing running"
        elif count == 1:
            label = "Activity · 1 running"
        else:
            label = f"Activity · {count} running"
        self.query_one("#activity-title", Static).update(label)

    def _set_status(self, message: str, *, warning: bool = False) -> None:
        status = self.query_one("#activity-status", Static)
        if not message:
            status.update("")
            status.remove_class("visible")
            return
        safe = escape(message)
        status.update(f"[yellow]{safe}[/yellow]" if warning else f"[green]{safe}[/green]")
        status.add_class("visible")

    def _refresh_tail(self) -> None:
        log = self.query_one(RichLog)
        pid = self._selected_pid()
        if pid is None:
            if self._tail_pid is not None:
                log.clear()
                self._tail_pid = None
                self._tail_body = ""
            return
        query = getattr(self._rt.kernel, "bash_tail", None)
        body = tail_body(query(pid, _TAIL_LINES)) if callable(query) else ""
        if pid == self._tail_pid and body == self._tail_body:
            return
        self._tail_pid = pid
        self._tail_body = body
        log.clear()
        log.write(Text(body or "(no output yet)"))

    # -- events ----------------------------------------------------------
    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        del event
        self._tail_pid = None
        self._refresh_tail()

    # -- actions ---------------------------------------------------------
    def action_close(self) -> None:
        self.dismiss(None)

    def action_kill(self) -> None:
        pid = self._selected_pid()
        if pid is None:
            return
        kill = getattr(self._rt.kernel, "kill_bash", None)
        try:
            killed = bool(kill(pid)) if callable(kill) else False
        except Exception:
            killed = False
        self._set_status(
            f"Killed job pid {pid}." if killed else f"Job pid {pid} is no longer running.",
            warning=not killed,
        )
        self._pids = []
        self._refresh(force=True)
