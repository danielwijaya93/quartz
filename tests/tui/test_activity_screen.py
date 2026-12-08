"""The live activity dashboard: row binding, tab filter, tail, kill."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from textual.app import App
from textual.widgets import DataTable, RichLog, Tabs

from quartz.tui.activity_screen import ActivityScreen, tail_body


class _Kernel:
    def __init__(self, jobs: list[dict[str, Any]], tails: dict[int, str] | None = None) -> None:
        self.jobs = [dict(job) for job in jobs]
        self.tails = tails or {}
        self.killed: list[int] = []

    def running_bash_jobs(self) -> list[dict[str, Any]]:
        return [dict(job) for job in self.jobs]

    def bash_tail(self, pid: int, lines: int = 200) -> tuple[bool, str]:
        del lines
        return True, self.tails.get(pid, "")

    def kill_bash(self, pid: int) -> bool:
        self.killed.append(pid)
        self.jobs = [job for job in self.jobs if job["pid"] != pid]
        return True


class _Host(App[None]):
    def __init__(self, screen: ActivityScreen) -> None:
        super().__init__()
        self._screen = screen

    def on_mount(self) -> None:
        self.push_screen(self._screen)


def _jobs() -> list[dict[str, Any]]:
    return [
        {"pid": 11, "command": "pytest -q", "elapsed_s": 12.0, "kind": "bash"},
        {"pid": 22, "command": "quartz -p 'summarise docs'", "elapsed_s": 3.0, "kind": "subagent"},
    ]


def _screen(jobs: list[dict[str, Any]], tails: dict[int, str] | None = None) -> tuple[ActivityScreen, _Kernel]:
    kernel = _Kernel(jobs, tails)
    return ActivityScreen(SimpleNamespace(kernel=kernel)), kernel  # type: ignore[arg-type]


def test_tail_body_accepts_the_kernel_tuple_and_plain_text() -> None:
    assert tail_body((True, "line")) == "line"
    assert tail_body((False, "line")) == ""
    assert tail_body("line") == "line"
    assert tail_body(None) == ""


async def test_bash_tab_lists_only_shell_jobs_and_tails_the_first() -> None:
    screen, _kernel = _screen(_jobs(), {11: "test output"})
    app = _Host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        table = screen.query_one(DataTable)
        assert table.row_count == 1
        assert str(table.get_cell_at((0, 0))) == "11"
        tail = screen.query_one(RichLog)
        assert "test output" in "\n".join(str(line) for line in tail.lines)


async def test_the_workers_tab_shows_subagents_only() -> None:
    screen, _kernel = _screen(_jobs())
    app = _Host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        screen.query_one(Tabs).active = "workers"
        await pilot.pause()
        table = screen.query_one(DataTable)
        assert table.row_count == 1
        assert str(table.get_cell_at((0, 0))) == "22"


async def test_k_kills_the_highlighted_job() -> None:
    screen, kernel = _screen(_jobs())
    app = _Host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press("k")
        await pilot.pause()
        assert kernel.killed == [11]
        assert screen.query_one(DataTable).row_count == 0


async def test_escape_closes_the_screen() -> None:
    screen, _kernel = _screen(_jobs())
    app = _Host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, ActivityScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, ActivityScreen)



async def test_the_title_counts_in_english() -> None:
    from textual.widgets import Static

    screen, _kernel = _screen(_jobs())
    app = _Host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert "1 job" in str(screen.query_one("#activity-title", Static).render())
        screen.query_one(Tabs).active = "workers"
        await pilot.pause()
        assert "1 worker" in str(screen.query_one("#activity-title", Static).render())


async def test_the_screen_fills_the_inline_region(tmp_path: Path) -> None:
    """A screen whose children are all `%`/`1fr` reports zero intrinsic height.

    In a normal App that is invisible (the screen gets the terminal anyway); in
    the inline dock Textual asks the screen how many rows it needs, so a missing
    `height: 100%` renders the screen into nothing.
    """
    from textual.geometry import Size

    screen, _kernel = _screen(_jobs())
    app = _Host(screen)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert screen._get_inline_height(Size(100, 30)) == 30
