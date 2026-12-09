"""Live dashboard for background bash jobs and subagent workers.

The old `/jobs` flow printed a snapshot and then re-opened a picker for every
action, so the elapsed time was already stale by the time it rendered and the
output tail was a moment in the past. This screen treats jobs as what they are:
a small table that updates while it is open, with the tail of the selected job
underneath and a kill binding that acts on the highlighted row.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import DataTable, RichLog, Static, Tab, Tabs

from quartz.kernel.intent import describe_job_label
from quartz.tui.render import _fmt_stopwatch

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

_HINT = " tabs switch · ↑/↓ select · k kill · esc close"
_TAIL_LINES = 200


def tail_body(raw: Any) -> str:
    """Normalise ``bash_tail``: kernels answer ``(ok, text)``, tests may pass text."""
    if isinstance(raw, tuple):
        ok, text = raw if len(raw) == 2 else (False, "")
        return str(text) if ok and text else ""
    return str(raw) if raw else ""


class ActivityScreen(ModalScreen[None]):
    """Full-height table of running jobs plus the selected job's output tail."""

    BINDINGS: ClassVar[list[Any]] = [
        Binding("escape", "close", "Close", priority=True),
        Binding("q", "close", show=False, priority=True),
        Binding("k", "kill", "Kill job"),
    ]

    DEFAULT_CSS = """
    ActivityScreen {
        align: center middle;
        background: $background 60%;
    }
    ActivityScreen #dialog {
        width: 95%;
        max-width: 120;
        height: auto;
        border: round $accent;
        background: $surface;
        padding: 0 1;
    }
    ActivityScreen #activity-title {
        text-style: bold;
        color: $accent;
    }
    ActivityScreen #kinds {
        height: 2;
    }
    ActivityScreen #jobs {
        height: 8;
    }
    ActivityScreen #tail {
        height: 6;
        border-top: solid $panel;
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
            yield Static(" Activity", id="activity-title")
            yield Tabs(Tab("Bash", id="bash"), Tab("Workers", id="workers"), id="kinds")
            yield DataTable(id="jobs", cursor_type="row", zebra_stripes=True)
            # The tail is read-only display; keeping it out of the focus chain
            # means one Tab goes table -> tabs, not table -> tail -> tabs.
            tail = RichLog(id="tail", max_lines=400, wrap=True, markup=False)
            tail.can_focus = False
            yield tail
            yield Static(_HINT, id="activity-hint")

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_column("pid", key="pid", width=8)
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
    def _kind(self) -> str:
        active = self.query_one(Tabs).active
        return "subagent" if active == "workers" else "bash"

    def _running_jobs(self) -> list[dict[str, Any]]:
        query = getattr(self._rt.kernel, "running_bash_jobs", None)
        try:
            jobs = list(query()) if callable(query) else []
        except Exception:
            return []
        kind = self._kind()
        return [job for job in jobs if str(job.get("kind", "bash")) == kind]

    def _table(self) -> DataTable:
        return self.query_one(DataTable)

    def _refresh(self, *, force: bool = False) -> None:
        jobs = self._running_jobs()
        pids = [int(job.get("pid", 0) or 0) for job in jobs]
        table = self._table()
        if force or pids != self._pids:
            table.clear()
            for job, pid in zip(jobs, pids, strict=True):
                table.add_row(
                    str(pid),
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
        noun = "worker" if self._kind() == "subagent" else "job"
        count = len(self._pids)
        if not count:
            label = " Activity · nothing running"
        else:
            label = f" Activity · {count} {noun if count == 1 else noun + 's'}"
        self.query_one("#activity-title", Static).update(label)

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
    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        del event
        self._pids = []
        self._rows = {}
        self._tail_pid = None
        self._refresh(force=True)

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
        self.notify(
            f"Killed job pid {pid}." if killed else f"Job pid {pid} is no longer running.",
            title="Quartz",
            severity="information" if killed else "warning",
            timeout=3,
        )
        self._pids = []
        self._refresh(force=True)
