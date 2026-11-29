"""Tests for git branch detection in `quartz.web.session`."""

from __future__ import annotations

import subprocess
from pathlib import Path

from quartz.web.session import _git_branch


def test_git_branch_returns_none_for_non_git_dir(tmp_path: Path) -> None:
    assert _git_branch(tmp_path) is None


def test_git_branch_returns_active_branch_name(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-b", "feat/demo"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    (tmp_path / "a.txt").write_text("hi")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    assert _git_branch(tmp_path) == "feat/demo"


def test_git_branch_returns_short_sha_for_detached_head(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    (tmp_path / "a.txt").write_text("hi")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "--detach", "HEAD"], cwd=tmp_path, check=True, capture_output=True)

    branch = _git_branch(tmp_path)
    assert branch is not None
    assert len(branch) >= 7


def test_turn_end_frame_includes_git_branch_when_provided() -> None:
    from quartz.core.turn import TurnOutcome, TurnStatus
    from quartz.web.snapshot import _turn_end_frame

    outcome = TurnOutcome(TurnStatus.OK, tokens=10, elapsed_s=0.5)
    assert "gitBranch" not in _turn_end_frame(outcome)
    assert _turn_end_frame(outcome, git_branch="main")["gitBranch"] == "main"
    assert _turn_end_frame(outcome, git_branch=None)["gitBranch"] is None


def test_emit_turn_end_reflects_branch_switch(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from quartz.core.turn import TurnOutcome, TurnStatus
    from quartz.web.bg_watcher import BackgroundEventWatcher
    from quartz.web.sink_hub import SinkHub
    from quartz.web.snapshot import clear_git_branch_cache
    from quartz.web.turn_coordinator import TurnCoordinator

    subprocess.run(["git", "init", "-b", "feat/demo"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "a.txt").write_text("hi")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    clear_git_branch_cache()
    assert _git_branch(tmp_path) == "feat/demo"

    subprocess.run(["git", "checkout", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)

    frames: list[dict[str, object]] = []
    runtime = SimpleNamespace(
        cwd=tmp_path,
        max_context_tokens=1000,
        usage_stats=SimpleNamespace(context_pct=lambda _m: 0.0, cache_hit_rate=0.0, total_cost_usd=0.0),
    )
    coordinator = TurnCoordinator(
        emit=frames.append,
        get_runtime=lambda: runtime,  # type: ignore[arg-type,return-value]
        require_runtime=lambda: runtime,  # type: ignore[arg-type,return-value]
        sink_hub=SinkHub(),
        bg_watcher=BackgroundEventWatcher(
            is_current_runtime=lambda _rt: True,
            is_turn_running=lambda: False,
            resolve_loop=lambda: None,
            on_events_ready=lambda _rt: False,
        ),
        reject_permission=lambda: None,
        runner=lambda *a, **kw: TurnOutcome(TurnStatus.OK),
    )
    coordinator._emit_turn_end(TurnOutcome(TurnStatus.OK, tokens=5, elapsed_s=0.1))

    assert len(frames) == 1
    assert frames[0]["type"] == "turn_end"
    assert frames[0]["gitBranch"] == "main"
