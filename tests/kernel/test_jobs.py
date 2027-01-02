"""Background bash jobs: registry, inline wait budget, action classification.

Merged from `test_jobs.py`, `test_inline_wait.py`, `test_actions.py`.
"""

from __future__ import annotations

import asyncio
import io
import time
import warnings
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

import quartz.tui.render as ui
from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.kernel.actions import classify_cell_actions
from quartz.kernel.bash_jobs import BashResult
from quartz.kernel.client import KernelClient
from quartz.kernel.host_bash import DEFAULT_INLINE_WAIT_S, HostBashManager
from quartz.kernel.intent import describe_cell_intent, describe_job_label
from quartz.tui.banner import BannerState, format_banner_plain
from quartz.tui.command_modals import _handle_slash_command_async
from quartz.tui.render import BlockPrinter

# --- from test_jobs.py ---


def test_describe_job_label_known_shapes() -> None:
    assert describe_job_label("uv run pytest -q") == "Run pytest"
    assert describe_job_label("git log --oneline") == "git log"
    assert describe_job_label("gh pr view 22") == "gh pr view"
    assert describe_job_label("cat ~/.quartz/log") == "Read ~/.quartz/log"
    assert describe_job_label("rg foo agent/") == 'Search "foo" in agent/'
    assert describe_job_label("ls .worktrees/") == "List .worktrees/"


def test_describe_job_label_quartz_worker() -> None:
    assert (
        describe_job_label('uv run quartz -p "fix the frozen spinner" -r abc --fork --cwd .worktrees/feat-spinner')
        == "Quartz: fix the frozen spinner · feat-spinner"
    )
    # Bare quartz run and long prompt truncation
    assert describe_job_label("quartz --help") == "Run quartz"
    long = 'uv run quartz -p "' + ("x" * 80) + '" -r abc --fork'
    out = describe_job_label(long)
    assert out.startswith("Quartz: ")
    assert len(out) <= 60


def test_describe_job_label_quartz_worker_launcher_plumbing() -> None:
    """``-p "$(cat <prompt_file>)"`` must not leak into the label (repro)."""
    # cwd is .worktrees/feat/... so the basename is the leaf worktree name.
    assert (
        describe_job_label(
            'uv run quartz -p "$(cat .worktrees/.worker-prompt-readme.md)" '
            "-r sid --fork --cwd .worktrees/feat/bottom-bar-compact"
        )
        == "Quartz worker · bottom-bar-compact"
    )
    # Launched-from-file variants: $(cat ...), backticks, and bare `cat ...`.
    assert (
        describe_job_label('uv run quartz -p "$(cat /tmp/prompt.txt)" -r sid --fork --cwd .worktrees/foo')
        == "Quartz worker · foo"
    )
    assert (
        describe_job_label('uv run quartz -p "`cat /tmp/prompt.txt`" -r sid --fork --cwd .worktrees/foo')
        == "Quartz worker · foo"
    )
    assert (
        describe_job_label('uv run quartz -p "cat prompt.txt" -r sid --fork --cwd .worktrees/foo')
        == "Quartz worker · foo"
    )
    # Long-form prompt flags carrying the same plumbing behave identically.
    assert (
        describe_job_label('uv run quartz --prompt "$(cat /tmp/p.txt)" --cwd .worktrees/docs-readme')
        == "Quartz worker · docs-readme"
    )
    assert (
        describe_job_label("uv run quartz --prompt=$(cat /tmp/p.txt) --cwd .worktrees/docs-readme")
        == "Quartz worker · docs-readme"
    )
    assert (
        describe_job_label('uv run quartz -p"$(cat /tmp/p.txt)" --cwd .worktrees/docs-readme')
        == "Quartz worker · docs-readme"
    )
    # Without a cwd the plumbing still collapses to a bare worker label.
    assert describe_job_label('uv run quartz -p "$(cat /tmp/prompt.txt)" -r sid --fork') == "Quartz worker"
    # The readme-style variant resolves by its worktree.
    assert (
        describe_job_label('uv run quartz -p "$(cat .worktrees/.worker-prompt-readme.md)" --cwd .worktrees/docs-readme')
        == "Quartz worker · docs-readme"
    )


def test_describe_job_label_quartz_worker_empty_prompt() -> None:
    """A prompt that was passed but is empty still means a forked worker."""
    assert describe_job_label("quartz --cwd .worktrees/foo -p ''") == "Quartz worker · foo"
    assert describe_job_label("quartz -p ''") == "Quartz worker"
    # ... while a prompt-less invocation keeps the Run quartz fallback.
    assert describe_job_label("quartz --help") == "Run quartz"
    assert describe_job_label("quartz") == "Run quartz"
    assert describe_job_label("uv run quartz") == "Run quartz"


def test_describe_job_label_fallback_never_raises() -> None:
    assert describe_job_label("") == "Background job"
    assert describe_job_label("   ") == "Background job"
    assert describe_job_label("sleep 10") == "sleep 10"
    assert describe_job_label("unknown-tool --flag") == "Run unknown-tool"
    # Defensive on weird input
    assert isinstance(describe_job_label("\x00\xff"), str)
    assert len(describe_job_label("\x00\xff")) <= 60


def test_describe_job_label_strips_setup_prefixes() -> None:
    assert "pytest" in describe_job_label("cd /some/worktree && .venv/bin/python -m pytest tests/ -q")
    assert describe_job_label("export A=1; harbor run --job-name ab074-x") == "harbor: ab074-x"
    assert describe_job_label("FOO=1 make test") == "make test"
    assert describe_job_label("cd /tmp && sleep 10") == "sleep 10"
    assert describe_job_label("env FOO=1 make test") == "make test"
    assert describe_job_label("uv run make test") == "make test"
    assert describe_job_label("cd /some/dir") == "dir"
    assert describe_job_label("python -m http.server 8000") == "http.server"
    assert describe_job_label("python scripts/run.py --x") == "run.py"
    assert describe_job_label("./scripts/deploy.sh") == "deploy.sh"
    assert describe_job_label('cd /tmp && python -m quartz -p "fix it"') == "Quartz: fix it"
    assert describe_job_label("export A=1") == "Background job"
    for command in ("cd /tmp", "export A=1", "env FOO=1"):
        assert describe_job_label(command) not in {"Run cd", "Run export", "Run env"}


def test_banner_shows_count_only_even_with_job_labels() -> None:
    usage = TurnUsage(prompt_tokens=0, cached_tokens=0)
    state = BannerState(
        model="m",
        effort=None,
        cwd="/tmp",
        usage=usage,
        max_context_tokens=100000,
        bg_count=2,
        bg_jobs=("Run pytest 2m", "git log 5s"),
        branch="",
    )
    line = format_banner_plain(state, width=140)[0]
    assert line.rstrip().endswith("· bg x2 · /jobs")
    assert "Run pytest" not in line
    assert "git log" not in line


def test_banner_count_without_jobs() -> None:
    usage = TurnUsage(prompt_tokens=0, cached_tokens=0)
    state = BannerState(
        model="m",
        effort=None,
        cwd="/tmp",
        usage=usage,
        max_context_tokens=100000,
        bg_count=3,
        bg_jobs=(),
        branch="",
    )
    line = format_banner_plain(state, width=140)[0]
    assert line.rstrip().endswith("· bg x3 · /jobs")


def test_describe_job_label_skips_shell_control_flow_and_boilerplate() -> None:
    loop_script = (
        "set -euo pipefail\n"
        "export FOO=1\n"
        "# iterate over ids\n"
        "for id in a b c; do\n"
        '  python scripts/analyze.py "$id"\n'
        "done\n"
    )
    assert describe_job_label(loop_script) == "analyze.py"

    array_script = (
        "set -e\n"
        "export DEEPSEEK_API_KEY=secret\n"
        "TASKS=(\n"
        "  --include-task-name alpha\n"
        "  --include-task-name beta\n"
        ")\n"
        'harbor run --job-name tb2-meter-10 "${TASKS[@]}"\n'
    )
    assert describe_job_label(array_script) == "harbor: tb2-meter-10"

    assert describe_job_label("for id in 1 2; do sleep 5; done") == "sleep 5"


async def test_kernel_all_bash_jobs_includes_finished_and_output(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell("bg = spawn('echo alpha; echo beta'); await bg")
        assert res.ok
        all_jobs = kernel.all_bash_jobs()
        job = next(j for j in all_jobs if j.get("command") == "echo alpha; echo beta")
        assert job["status"] == "done"
        assert job["exit_code"] == 0
        ok, output = kernel.bash_output(int(job["pid"]))
        assert ok
        assert "alpha" in output
        assert "beta" in output
    finally:
        await kernel.aclose()


async def test_kernel_running_bash_jobs_roundtrip(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell("bg = spawn('sleep 0.4 && echo jobs_ok')")
        assert res.ok
        # bg_jobs push follows bg_count; poll briefly for arrival.
        jobs: list[dict] = []
        for _ in range(50):
            jobs = kernel.running_bash_jobs()
            if jobs:
                break
            await asyncio.sleep(0.05)
        assert len(jobs) == 1
        assert jobs[0]["command"] == "sleep 0.4 && echo jobs_ok"
        assert isinstance(jobs[0]["pid"], int)
        assert float(jobs[0]["elapsed_s"]) >= 0
        # started_at stamp enables host-side recompute (frozen-elapsed fix)
        assert isinstance(jobs[0].get("started_at"), float)
        first_pid = jobs[0]["pid"]
        first_elapsed = float(jobs[0]["elapsed_s"])
        # Read again after a beat: same job, live (increasing) elapsed.
        await asyncio.sleep(0.15)
        jobs2 = kernel.running_bash_jobs()
        assert len(jobs2) == 1
        assert jobs2[0]["pid"] == first_pid
        assert float(jobs2[0]["elapsed_s"]) >= first_elapsed
        assert float(jobs2[0]["elapsed_s"]) > 0  # was frozen at ~0 before the fix
        events = kernel.wait_for_events(timeout=3.0)
        assert events and events[0]["event"] == "bash_done"
        assert kernel.running_bash_count() == 0
    finally:
        kernel.close()


def test_running_bash_jobs_live_query_has_no_push_cache(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        assert not hasattr(kernel, "_running_bash_jobs")
        assert not hasattr(kernel, "_running_bash_count")
        assert kernel.running_bash_jobs() == []
        assert kernel.running_bash_count() == 0
        # Legacy bg_count/bg_jobs frames are ignored; event frames are still consumed.
        assert kernel._handle_common_proto_message({"type": "bg_count", "count": 5}) is False
        assert kernel._handle_common_proto_message({"type": "bg_jobs", "jobs": [{"pid": 123}]}) is False
        assert kernel._handle_common_proto_message({"type": "event", "event": "bash_done"}) is True
        assert kernel.running_bash_count() == 0
    finally:
        kernel.close()


async def test_jobs_slash_command_lists_and_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    test_printer = BlockPrinter(test_console)

    monkeypatch.setattr(ui, "printer", test_printer)
    rt = AgentRuntime(
        cwd=tmp_path,
        kernel=KernelClient(cwd=tmp_path),
        client=None,
        provider_name="test",
        model="m",
        effort=None,
        system_prompt="",
        active_session=None,
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=100000,
        compact_reserve_tokens=10000,
        keep_recent_tokens=10000,
        verbose=False,
        plain_output=True,
        headless=True,
    )
    try:
        rt.kernel.start()
        assert await _handle_slash_command_async(rt, "/jobs") is False
        assert "No background jobs" in buf.getvalue()
        await rt.kernel.exec_cell("bg = spawn('sleep 0.4')")
        jobs: list[dict] = []
        for _ in range(50):
            jobs = rt.kernel.running_bash_jobs()
            if jobs:
                break
            await asyncio.sleep(0.05)
        assert len(jobs) == 1
        buf.seek(0)
        buf.truncate(0)
        assert await _handle_slash_command_async(rt, "/jobs") is False
        out = buf.getvalue()
        assert "PID" in out
        assert "[bash]" in out
        assert "sleep 0.4" in out
    finally:
        rt.kernel.close()


def test_dock_progress_shows_bg_jobs_when_idle() -> None:
    from quartz.tui.native_dock import NativeDock
    from quartz.tui.native_renderer import build_bg_jobs_renderable

    dock = NativeDock.__new__(NativeDock)
    dock._lock = __import__("threading").RLock()
    dock._turn_running = False
    dock._aborting = False
    dock._replaying = False
    dock._replay_buffer = []
    dock._live_renderable = None
    dock._transient_status = None
    dock._bg_jobs = [{"pid": 4242, "command": "uv run pytest -q", "elapsed_s": 12.3}]
    assert dock._progress_renderable() is None
    buf = io.StringIO()
    Console(file=buf, force_terminal=False, width=100, color_system=None).print(
        build_bg_jobs_renderable(dock._bg_jobs, width=100)
    )
    text = buf.getvalue()
    assert "uv run pytest -q" in text
    assert "running" in text


def test_slash_command_not_steered_while_turn_running(tmp_path: Path) -> None:
    """submit_input must route /... to slash handling even mid-turn.

    The example is `/vars` deliberately: it asks the kernel a question, so it is one of
    the commands that really does queue behind the turn. (A command that never waits,
    such as `/jobs`, answers immediately instead -- see
    `test_jobs_answers_while_a_turn_is_running`.)
    """
    dock = _bare_dock(turn_running=True)
    launched: list = []
    dock._launch_worker = lambda fn: fn()  # type: ignore[assignment]
    dock._handle_submitted_idle = lambda text: launched.append(text)  # type: ignore[assignment]
    dock.submit_input("/vars")
    assert dock._steering_queue.empty(), "slash input must not become a steering message"
    assert launched == ["/vars"]
    # Non-slash input while running DOES steer.
    dock.submit_input("keep going")
    assert not dock._steering_queue.empty()


def _bare_dock(turn_running: bool) -> Any:
    """A dock with just the state `submit_input` touches."""
    import queue
    import threading

    from quartz.tui.native_dock import NativeDock

    dock = NativeDock.__new__(NativeDock)
    dock._turn_running = turn_running
    dock._replaying = False
    dock._replay_buffer = []
    dock._submit_mode = "steer"
    dock._queued_prompts = []
    dock._bg_count = 0
    dock._bg_jobs = []
    dock._steering_queue = queue.Queue()
    dock._active_tracker = None
    dock._lock = threading.RLock()
    dock._loop = None
    dock._refresh_bg_count = lambda: None  # type: ignore[assignment]
    dock._invalidate = lambda: None  # type: ignore[assignment]
    dock.exit = lambda: None  # type: ignore[assignment]
    return dock


def test_immediate_command_runs_while_a_turn_is_running(tmp_path: Path, monkeypatch) -> None:
    """`/settings` answers mid-turn instead of waiting behind the worker lock.

    The bug: a slash command typed during a turn went through `_launch_worker`,
    which blocks on `_worker_lock` -- held for the whole turn -- so the command and
    its output both arrived only after the turn ended.
    """
    import quartz.tui.command_modals as commands

    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    dock = _bare_dock(turn_running=True)
    dock.rt = SimpleNamespace(progress_every=5)  # type: ignore[assignment]

    calls: list[str] = []
    real = commands.COMMAND_REGISTRY.get("/settings").handler  # type: ignore[union-attr]

    def _record(rt: Any, arg: str) -> bool | None:
        calls.append(arg)
        return False

    monkeypatch.setattr(commands.COMMAND_REGISTRY.get("/settings"), "handler", _record)  # type: ignore[arg-type]
    assert real is not None

    queued: list[Any] = []
    dock._launch_worker = lambda fn: queued.append(fn)  # type: ignore[assignment]
    dock._launch_immediate = lambda fn: asyncio.run(fn())  # type: ignore[assignment]

    dock._handle_local_command("/settings progress 20")

    assert calls == ["progress 20"]
    assert queued == [], "it must not go through the worker lock"


def test_jobs_answers_while_a_turn_is_running(tmp_path: Path, monkeypatch) -> None:
    """`/jobs` reports background jobs mid-turn instead of queueing behind the turn.

    The bug: `/jobs` was registered as non-immediate on the grounds that it reads the
    kernel, so typing it during a turn only printed "queued -- runs when this turn
    finishes" and showed nothing until the turn ended. That made it useless for the one
    thing it is for: seeing the work happening *now*. The handler reads the cached
    `bg_jobs` snapshot the worker pushes, so it never blocks.
    """

    dock = _bare_dock(turn_running=True)
    dock.rt = SimpleNamespace(
        kernel=SimpleNamespace(
            running_bash_jobs=lambda: [{"pid": 4242, "command": "uv run pytest -q", "elapsed_s": 12.0}]
        )
    )  # type: ignore[assignment]

    printed: list[str] = []

    def _block(renderable: Any) -> None:
        if hasattr(renderable, "plain"):
            printed.append(renderable.plain)
            return
        buf = io.StringIO()
        Console(file=buf, force_terminal=False, width=120, color_system=None).print(renderable)
        printed.append(buf.getvalue())

    monkeypatch.setattr(
        "quartz.tui.command_render._active_printer",
        lambda: SimpleNamespace(block=_block),
    )

    queued: list[Any] = []
    dock._launch_worker = lambda fn: queued.append(fn)  # type: ignore[assignment]
    dock._launch_immediate = lambda fn: asyncio.run(fn())  # type: ignore[assignment]

    dock._handle_local_command("/jobs")

    assert queued == [], "it must not go through the worker lock"
    shown = "\n".join(printed)
    assert "4242" in shown, "the pid must be shown while the turn is still running"
    assert "Run pytest" in shown, "the job is labelled, not dumped as a raw command"


def test_mcp_answers_while_a_turn_is_running(tmp_path: Path, monkeypatch) -> None:
    """`/mcp list` runs immediately beside a live turn without queueing behind it."""
    cfg_path = tmp_path / "mcp.json"
    cfg_path.write_text('{"mcpServers": {"demo": {"url": "https://example.com/mcp"}}}\n', encoding="utf-8")
    monkeypatch.setattr("quartz.core.commands.mcp_cmds.default_mcp_config_path", lambda: cfg_path)

    dock = _bare_dock(turn_running=True)
    dock.rt = SimpleNamespace(cwd=tmp_path, headless=True, kernel=SimpleNamespace())  # type: ignore[assignment]

    printed: list[str] = []
    monkeypatch.setattr(
        "quartz.tui.command_render._print",
        lambda msg: printed.append(str(msg)),
    )

    queued: list[Any] = []
    dock._launch_worker = lambda fn: queued.append(fn)  # type: ignore[assignment]
    dock._launch_immediate = lambda fn: asyncio.run(fn())  # type: ignore[assignment]

    dock._handle_local_command("/mcp list")

    assert queued == [], "/mcp must not queue behind a live turn"
    shown = "\n".join(printed)
    assert "demo" in shown


def test_non_immediate_command_queues_and_says_so(tmp_path: Path, monkeypatch) -> None:
    """A turn-mutating command waits for the turn, and no longer waits silently."""
    import quartz.tui.command_modals as commands
    import quartz.tui.native_dock as dock_mod

    dock = _bare_dock(turn_running=True)
    dock.rt = SimpleNamespace()  # type: ignore[assignment]
    monkeypatch.setattr(commands, "_handle_slash_command", lambda rt, text: False)

    printed: list[str] = []
    monkeypatch.setattr(
        dock_mod,
        "_active_printer",
        lambda: SimpleNamespace(block=lambda r: printed.append(r.plain)),
    )

    queued: list[Any] = []
    dock._launch_worker = lambda fn: queued.append(fn)  # type: ignore[assignment]

    dock._handle_local_command("/compact")

    assert len(queued) == 1, "/compact queues behind the turn"
    assert len(printed) == 1
    assert "queued" in printed[0] and "/compact" in printed[0]
    assert commands.COMMAND_REGISTRY.get("/compact").immediate is False  # type: ignore[union-attr]
    assert commands.COMMAND_REGISTRY.get("/mcp").immediate is True  # type: ignore[union-attr]
    assert commands.COMMAND_REGISTRY.get("/helpers").immediate is True  # type: ignore[union-attr]
    assert commands.COMMAND_REGISTRY.get("/settings").immediate is True  # type: ignore[union-attr]
    assert commands.COMMAND_REGISTRY.get("/help").immediate is True  # type: ignore[union-attr]
    assert commands.COMMAND_REGISTRY.get("/jobs").immediate is True  # type: ignore[union-attr]


async def test_bash_worker_command_uses_subagent_tracking(tmp_path: Path) -> None:
    # A `python -m quartz -p ...` command started via bash() is auto-detected
    # as a worker. The trailing comment keeps the real process a harmless
    # sleep; detection scans the full command string.
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r = await kernel.exec_cell(
            "h = spawn('sleep 5 # python -m quartz -p hi')\n"
            "jobs = bash_jobs()\n"
            "mine = [j for j in jobs if j.get('pid') == h.pid]\n"
            "print(mine[0].get('kind') if mine else 'missing')\n"
            "h.kill()"
        )
        assert r.ok, r.stderr
        assert "subagent" in r.stdout
    finally:
        kernel.close()


async def test_bash_result_returncode_and_handle_exit_code() -> None:
    from quartz.kernel.bash_jobs import BashHandle, BashResult

    r = BashResult(exit_code=3, output="err", duration=0.1)
    assert r.returncode == 3

    handle = BashHandle("sleep 0.2", timeout=5.0, started_cell_id=None, on_done_callback=lambda _h: None)
    with pytest.raises(RuntimeError, match="await"):
        _ = handle.exit_code
    res = await handle
    assert res.exit_code == 0
    assert handle.exit_code == 0


# --- from test_inline_wait.py ---


def _manager(tmp_path: Path) -> HostBashManager:
    return HostBashManager(
        cwd=tmp_path,
        spawn_spec=lambda _cmd: (None, {}),
        on_bg_update=lambda *_args: None,
        on_event=lambda _ev: None,
    )


class TestBoundedInlineWait:
    async def test_never_exiting_command_returns_control(self, tmp_path: Path) -> None:
        """A server must not block the cell; it stays running for a later cell."""
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=1)
        try:
            cell_id = "cell-server"
            bm.begin_cell(cell_id)
            started = bm.start_bash("python3 -m http.server 0", timeout=None, cell_id=cell_id)
            pid = int(started["pid"])

            began = time.monotonic()
            out = await bm.run_cell_jobs_inline(cell_id)
            elapsed = time.monotonic() - began

            assert elapsed < 5, f"inline wait was not bounded: {elapsed:.1f}s"
            assert "still running" in out
            assert str(pid) in out
            assert "NOT killed" in out
            # It is genuinely still alive and pollable afterwards.
            assert bm.running_count() == 1
            assert any(j["pid"] == pid for j in bm.running_jobs())
        finally:
            bm.close_all()

    async def test_short_command_is_inlined_as_before(self, tmp_path: Path) -> None:
        """Under the budget, behaviour is unchanged: full output is inlined."""
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=30)
        try:
            cell_id = "cell-short"
            bm.begin_cell(cell_id)
            bm.start_bash("echo hello-inline", timeout=30, cell_id=cell_id)
            out = await bm.run_cell_jobs_inline(cell_id)
            assert "hello-inline" in out
            assert "still running" not in out
        finally:
            bm.close_all()

    async def test_budget_zero_never_blocks(self, tmp_path: Path) -> None:
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=0)
        try:
            cell_id = "cell-zero"
            bm.begin_cell(cell_id)
            bm.start_bash("sleep 30", timeout=30, cell_id=cell_id)
            began = time.monotonic()
            out = await bm.run_cell_jobs_inline(cell_id)
            assert time.monotonic() - began < 3
            assert "still running" in out
        finally:
            bm.close_all()

    async def test_none_restores_unbounded_wait(self, tmp_path: Path) -> None:
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=None)
        try:
            cell_id = "cell-unbounded"
            bm.begin_cell(cell_id)
            bm.start_bash("sleep 1; echo done-unbounded", timeout=30, cell_id=cell_id)
            out = await bm.run_cell_jobs_inline(cell_id)
            assert "done-unbounded" in out
        finally:
            bm.close_all()

    async def test_timed_out_job_stays_awaitable(self, tmp_path: Path) -> None:
        """After a bounded cutover the model can still await the same handle to completion."""
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=0.2)
        try:
            cell_id = "cell-later"
            bm.begin_cell(cell_id)
            bm.start_bash("sleep 1; echo later-output", timeout=30, cell_id=cell_id)
            out = await bm.run_cell_jobs_inline(cell_id)
            assert "still running" in out
            handle = next(iter(bm._running.values()))
            res = await asyncio.wait_for(handle, timeout=10)
            assert "later-output" in res.output
        finally:
            bm.close_all()


class TestRecoveringACutoverJob:
    async def test_output_readable_after_cutover(self, tmp_path: Path) -> None:
        """A job cut off by the budget must still yield its output by pid."""
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=0)
        try:
            cell_id = "cell-recover"
            bm.begin_cell(cell_id)
            started = bm.start_bash("echo partial-line; sleep 5; echo tail-line", cell_id=cell_id)
            pid = int(started["pid"])
            out = await bm.run_cell_jobs_inline(cell_id)
            assert "still running" in out
            found, text = bm.output_job(pid)
            for _ in range(50):  # the reader task drains the pipe a tick later
                if "partial-line" in text:
                    break
                await asyncio.sleep(0.1)
                found, text = bm.output_job(pid)
            assert found and "partial-line" in text
            assert "wait_job" in out and "job_output" in out
        finally:
            bm.close_all()

    async def test_wait_job_collects_the_rest(self, tmp_path: Path) -> None:
        bm = _manager(tmp_path)
        bm.configure(headless=True, inline_wait_s=0)
        try:
            cell_id = "cell-waitjob"
            bm.begin_cell(cell_id)
            started = bm.start_bash("sleep 1; echo finished-later", cell_id=cell_id)
            pid = int(started["pid"])
            await bm.run_cell_jobs_inline(cell_id)
            res = await bm.wait_job(pid)
            assert "finished-later" in res["output"]
            assert res["exit_code"] == 0
        finally:
            bm.close_all()


class TestBashResultErgonomics:
    def test_result_reports_pid_and_stopped(self) -> None:
        """`bash(...)` / `await spawn(...)` yields a finished result; .pid/.running must not raise."""
        res = BashResult(exit_code=0, output="hi", duration=0.1, pid=4321)
        assert res.pid == 4321
        assert res.running is False
        assert res.returncode == 0

    def test_result_pid_defaults_to_none(self) -> None:
        assert BashResult(exit_code=0, output="", duration=0.0).pid is None


def test_default_budget_is_two_minutes() -> None:
    assert DEFAULT_INLINE_WAIT_S == 120.0


async def test_blocking_bash_supports_cwd_env_argv_and_clean_cut(tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r = await kernel.exec_cell(
            f"res = bash(['python3', '-c', 'import os; print(os.getcwd(), os.environ.get(\"QTEST\"))'], "
            f"cwd={str(sub)!r}, env={{'QTEST': 'ok'}})\n"
            "print(type(res).__name__, res.exit_code, res.output.strip())"
        )
        assert r.ok, r.stderr
        assert "BashResult 0" in r.stdout and str(sub) in r.stdout and "ok" in r.stdout

        # Clean cut: detach= is rejected on blocking bash(); await bash() raises TypeError.
        r_det = await kernel.exec_cell("bash('echo x', detach=True)")
        assert not r_det.ok and "TypeError" in r_det.stderr
        r_aw = await kernel.exec_cell("await bash('echo x')")
        assert not r_aw.ok and "TypeError" in r_aw.stderr
    finally:
        await kernel.aclose()


def test_oppi_truncate_head_tail_and_collapse_cr() -> None:
    from quartz.kernel.helpers._shared import _collapse_cr, _truncate

    lines = [f"line-{i:04d}-" + ("x" * 20) for i in range(100)]
    text = "\n".join(lines) + "\n"
    t = _truncate(text, 600, full_path="/tmp/fake.log")
    assert "chars truncated" in t and "lines " in t and "/tmp/fake.log" in t
    assert t.startswith("line-0000-") and t.endswith(lines[-1] + "\n")
    head_part, _, tail_part = t.partition("\n... [")
    assert len(tail_part) > len(head_part)
    assert _collapse_cr("10%\r50%\r100%\ndone\r\n") == "100%\ndone\n"


async def test_bash_handle_timeout_keeps_background_daemon_alive(tmp_path: Path) -> None:
    import contextlib
    import os
    import signal

    from quartz.kernel.bash_jobs import BashHandle

    pid_file = tmp_path / "daemon.pid"
    handle = BashHandle(
        f"nohup sleep 15 >/dev/null 2>&1 & echo $! > {pid_file}; sleep 15",
        timeout=1.0,
        started_cell_id="daemon-test",
        on_done_callback=lambda _h: None,
    )
    res = await handle
    assert res.timed_out is True
    dpid = int(pid_file.read_text(encoding="utf-8").strip())
    try:
        os.kill(dpid, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(dpid, signal.SIGKILL)


async def test_interactive_bash_cap_and_timeout_hint_vs_headless(tmp_path: Path) -> None:
    from quartz.kernel.types import (
        DEFAULT_BASH_TIMEOUT_S,
        DEFAULT_SPAWN_TIMEOUT_S,
        INTERACTIVE_BASH_DEFAULT_TIMEOUT_S,
    )

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        # Interactive mode: timeout > 120 and timeout=None are rejected with spawn() guidance.
        r_big = await kernel.exec_cell("bash('echo hi', timeout=300)")
        assert not r_big.ok and "ValueError" in r_big.stderr and "spawn(" in r_big.stderr

        r_none = await kernel.exec_cell("bash('echo hi', timeout=None)")
        assert not r_none.ok and "ValueError" in r_none.stderr and "spawn(" in r_none.stderr

        # Interactive timeout appends spawn() hint to BashResult.output.
        r_to = await kernel.exec_cell("res = bash('sleep 5', timeout=0.2); print(res.timed_out, res.output)")
        assert r_to.ok, r_to.stderr
        assert "True" in r_to.stdout and "spawn(cmd, timeout=600)" in r_to.stdout

        # Defaults via manager resolver.
        bm = kernel._bash_manager
        assert bm._resolve_timeout(None, blocking=True, timeout_unset=True) == INTERACTIVE_BASH_DEFAULT_TIMEOUT_S
        assert bm._resolve_timeout(None, blocking=False, timeout_unset=True) == DEFAULT_SPAWN_TIMEOUT_S

        # Headless mode: bash() allows >120s and defaults to 120s.
        kernel.configure(headless=True)
        assert bm._resolve_timeout(None, blocking=True, timeout_unset=True) == DEFAULT_BASH_TIMEOUT_S
        r_hl = await kernel.exec_cell("res = bash('echo headless_ok', timeout=300); print(res.output.strip())")
        assert r_hl.ok and "headless_ok" in r_hl.stdout
    finally:
        await kernel.aclose()


async def test_channel_mode_spawn_defaults_to_detached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(tmp_path / "bgjobs"))
    kernel = KernelClient(cwd=tmp_path)
    kernel.configure(headless=False, channel=True, session_id="chan-test-1")
    await kernel.astart()
    try:
        # In channel mode, spawn() without detach= defaults to detach=True.
        r = await kernel.exec_cell("h = spawn('echo CHAN_DET'); print(h.pid)")
        assert r.ok, r.stderr
        pid = int(r.stdout.strip().splitlines()[-1])
        res = await kernel.exec_cell(
            f"out = await wait_job({pid}, timeout=15); print(out.exit_code, out.output.strip())"
        )
        assert res.ok and "0 CHAN_DET" in res.stdout
        assert (tmp_path / "bgjobs").exists() and any((tmp_path / "bgjobs").iterdir())
    finally:
        await kernel.aclose()


def test_prompt_reflects_interactive_channel_and_headless_bash_spawn_defaults(tmp_path: Path) -> None:
    from quartz.core.prompt import build_system_prompt

    tui = build_system_prompt(tmp_path, headless=False, channel=False)
    chan = build_system_prompt(tmp_path, headless=False, channel=True)
    hl = build_system_prompt(tmp_path, headless=True, channel=False)

    assert "bash(command, cwd=None, timeout=30, env=None)" in tui
    assert "max 120s" in tui
    assert "spawn(command, cwd=None, timeout=600, env=None, detach=False)" in tui

    assert "spawn(command, cwd=None, timeout=600, env=None, detach=True)" in chan

    assert "bash(command, cwd=None, timeout=120, env=None)" in hl
    assert "up to 3600s" in hl
    assert "spawn(command, cwd=None, timeout=600, env=None, detach=False)" in hl


# --- from test_actions.py ---


def test_invalid_escape_sequence_emits_no_syntax_warning() -> None:
    code = r'rg("\(foo\)")'.replace("\\\\", "\\")
    # Verify our test string actually has single backslashes like rg("\(foo\)")
    code = 'rg("' + chr(92) + "(foo" + chr(92) + ')")'
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", SyntaxWarning)
        actions = classify_cell_actions(code)
        intent = describe_cell_intent(code)

    assert [w for w in caught if issubclass(w.category, SyntaxWarning)] == []
    assert actions == ["find"]
    assert "Search" in intent


def test_detached_registry_signal_skips_finished_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import signal

    from quartz.kernel.detached_jobs import DetachedJobRegistry

    monkeypatch.setenv("QUARTZ_BG_JOBS_DIR", str(tmp_path))
    reg = DetachedJobRegistry(spawn_spec=lambda _c: (None, {}))
    job_dir = tmp_path / "job-1"
    job_dir.mkdir()
    (job_dir / "result.json").write_text(json.dumps({"exit_code": 0, "duration": 0.1}), encoding="utf-8")

    killed: list[int] = []
    monkeypatch.setattr("os.killpg", lambda pid, sig: killed.append(pid))
    assert reg.signal(job_dir, {"pid": 99999}, signal.SIGTERM) is False
    assert killed == []


@pytest.mark.asyncio
async def test_bash_handle_caps_output_log_size(tmp_path: Path) -> None:
    from quartz.kernel.bash_jobs import BashHandle

    log_path = tmp_path / "output.log"
    handle = BashHandle(
        "python3 -c \"print('x' * 4000)\"",
        timeout=10.0,
        started_cell_id=None,
        on_done_callback=lambda _h: None,
        output_path=log_path,
        max_output_bytes=256,
    )
    res = await handle
    assert res.exit_code == 0
    written = log_path.read_text(encoding="utf-8")
    assert "output log capped at 256 bytes" in written
    assert log_path.stat().st_size < 512


def test_detached_registry_output_caps_large_reads(tmp_path: Path) -> None:
    from quartz.kernel.detached_jobs import DetachedJobRegistry

    job_dir = tmp_path / "job-big"
    job_dir.mkdir()
    (job_dir / "output.log").write_text("A" * 500 + "TAIL-MARKER", encoding="utf-8")

    out = DetachedJobRegistry.output(job_dir, max_bytes=64)
    assert "showing last 64 bytes" in out
    assert out.endswith("TAIL-MARKER")
    assert len(out) < 200


def test_bash_handle_tail_backward_seek_edge_cases(tmp_path: Path) -> None:
    from quartz.kernel.bash_jobs import BashHandle

    log = tmp_path / "big.log"
    # Multi-chunk file (> 256 KiB) with trailing newline
    lines = [f"line-{i:05d}-" + ("z" * 80) + "\n" for i in range(4000)]
    log.write_text("".join(lines), encoding="utf-8")

    h = BashHandle.__new__(BashHandle)
    h._result = None
    h._output_path = log
    h.dropped_lines = 0

    assert h.tail(0) == ""
    assert h.tail(50) == "".join(lines[-50:])

    # File without trailing newline
    no_nl = tmp_path / "no_nl.log"
    no_nl.write_text("a\nb\nc", encoding="utf-8")
    h._output_path = no_nl
    assert h.tail(2) == "b\nc"

    # CR progress collapsing preserved
    cr_log = tmp_path / "cr.log"
    cr_log.write_text("10%\r50%\r100%\ndone\n", encoding="utf-8")
    h._output_path = cr_log
    assert h.tail(2) == "100%\ndone\n"


@pytest.mark.asyncio
async def test_25_concurrent_spawn_jobs_do_not_exhaust_worker_threads() -> None:
    import sys
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from quartz.kernel.bash_jobs import BashHandle

    if sys.platform != "linux":
        pytest.skip("pidfd zero-thread wait is Linux-specific")

    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="q5testpool")
    old_executor = loop._default_executor  # type: ignore[attr-defined]
    loop.set_default_executor(executor)
    handles: list[BashHandle] = []
    try:
        for _ in range(25):
            handles.append(
                BashHandle("sleep 0.35", timeout=10.0, started_cell_id="t", on_done_callback=lambda _h: None)
            )
        await asyncio.sleep(0.08)
        threads_before_probe = [t.name for t in threading.enumerate() if t.name.startswith("q5testpool")]
        assert threads_before_probe == [], f"background jobs pinned worker threads: {threads_before_probe}"
        t0 = time.perf_counter()
        assert await asyncio.to_thread(lambda: "ok") == "ok"
        assert time.perf_counter() - t0 < 0.1
        results = await asyncio.gather(*handles)
        assert all(r.exit_code == 0 for r in results)
    finally:
        loop._default_executor = old_executor  # type: ignore[attr-defined]
        executor.shutdown(wait=True)


def test_output_spill_dir_caches_and_cleanup_removes_old_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from quartz.kernel import bash_jobs

    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    bash_jobs._SPILL_DIR_CACHE.clear()
    bash_jobs._SPILL_CLEANUP_DONE.clear()

    d1 = bash_jobs._output_spill_dir()
    old_file = d1 / "stale.txt"
    old_file.write_text("old", encoding="utf-8")
    very_old = time.time() - 90_000
    os.utime(old_file, (very_old, very_old))
    fresh_file = d1 / "fresh.txt"
    fresh_file.write_text("fresh", encoding="utf-8")

    # Repeated call hits cache without scanning/deleting.
    d2 = bash_jobs._output_spill_dir()
    assert d2 == d1
    assert old_file.exists()

    removed = bash_jobs.cleanup_output_spill_dir(d1)
    assert removed == 1
    assert not old_file.exists()
    assert fresh_file.exists()
