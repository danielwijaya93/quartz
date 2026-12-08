"""Tests for the project-local `.quartz/helpers.py` parallel `verify()` helper."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from quartz.kernel.helpers import load_helpers

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_verify_module() -> Any:
    loaded = load_helpers(cwd=REPO_ROOT, global_helpers_path=REPO_ROOT / ".nonexistent")
    assert "verify" in loaded.functions, f"verify() not loaded; warnings={loaded.warnings}"
    fn = loaded.functions["verify"]
    return fn, fn.__globals__


def test_project_helper_exports_verify() -> None:
    loaded = load_helpers(cwd=REPO_ROOT, global_helpers_path=REPO_ROOT / ".nonexistent")
    assert "verify" in loaded.infos
    info = loaded.infos["verify"]
    assert info.source == "project"
    assert "verify" in info.doc.lower() or "parallel" in info.doc.lower() or "check" in info.doc.lower()


async def test_verify_runs_checks_in_parallel_and_keeps_passing_output_lean(monkeypatch: pytest.MonkeyPatch) -> None:
    verify_fn, ns = _load_verify_module()
    started: list[str] = []
    barrier = asyncio.Event()

    async def fake_run(name: str, cmd: list[str], cwd: Path) -> Any:
        started.append(name)
        if len(started) >= 3:
            barrier.set()
        # Would deadlock/timeout if checks ran sequentially instead of concurrently
        await asyncio.wait_for(barrier.wait(), timeout=1.0)
        return ns["CheckResult"](name=name, command=cmd, exit_code=0, output=f"verbose {name} ok " * 20, duration=0.05)

    monkeypatch.setitem(ns, "_run_check", fake_run)
    result = await verify_fn("all")
    assert result.ok is True
    assert set(result.results.keys()) == {"ruff", "ty", "pytest"}
    summary = str(result)
    assert "PASS" in summary
    # Passing checks should not dump verbose stdout
    assert "verbose ruff ok" not in summary


async def test_verify_default_scope_runs_the_ci_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    verify_fn, ns = _load_verify_module()
    commands: dict[str, list[str]] = {}

    async def fake_run(name: str, cmd: list[str], cwd: Path) -> Any:
        commands[name] = cmd
        return ns["CheckResult"](name=name, command=cmd, exit_code=0, output="ok", duration=0.01)

    monkeypatch.setitem(ns, "_run_check", fake_run)

    res = await verify_fn()
    assert set(res.results.keys()) == {"ruff", "ty", "pytest"}
    # CI lints scripts/ too; verify has to agree or it passes what CI rejects.
    assert commands["ruff"][-3:] == ["src", "tests", "scripts"]


async def test_verify_failure_prints_only_failed_check_output(monkeypatch: pytest.MonkeyPatch) -> None:
    verify_fn, ns = _load_verify_module()

    async def fake_run(name: str, cmd: list[str], cwd: Path) -> Any:
        if name == "ty":
            return ns["CheckResult"](name=name, command=cmd, exit_code=1, output="src/foo.py:1: error: bad type", duration=0.2)
        return ns["CheckResult"](name=name, command=cmd, exit_code=0, output=f"{name} noisy passing output", duration=0.1)

    monkeypatch.setitem(ns, "_run_check", fake_run)
    res = await verify_fn("fast")
    assert res.ok is False
    assert set(res.results.keys()) == {"ruff", "ty"}
    rendered = str(res)
    assert "FAIL" in rendered
    assert "src/foo.py:1: error: bad type" in rendered
    assert "ruff noisy passing output" not in rendered


async def test_verify_rejects_unknown_scope() -> None:
    verify_fn, _ns = _load_verify_module()
    with pytest.raises(ValueError, match="Unknown scope"):
        await verify_fn("bogus")


async def test_verify_gen_index_runs_before_checks_and_stops_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    verify_fn, ns = _load_verify_module()
    order: list[str] = []
    commands: dict[str, list[str]] = {}

    async def fake_run(name: str, cmd: list[str], cwd: Path) -> Any:
        order.append(name)
        commands[name] = cmd
        if name == "gen_index":
            return ns["CheckResult"](name=name, command=cmd, exit_code=1, output="index failed", duration=0.02)
        return ns["CheckResult"](name=name, command=cmd, exit_code=0, output="ok", duration=0.01)

    monkeypatch.setitem(ns, "_run_check", fake_run)
    res = await verify_fn("fast", gen_index=True)
    assert res.ok is False
    assert order == ["gen_index"]
    # --check, not a rewrite: verify reports drift the way CI does.
    assert commands["gen_index"][-1] == "--check"
    assert "index failed" in str(res)
