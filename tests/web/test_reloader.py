"""Unit tests for smart hot reload in `quartz web --reload`."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from quartz.web.reloader import (
    RELOADED_ENV_VAR,
    SmartReloader,
    build_reexec_argv,
    has_active_turns,
    is_python_source_file,
    serve_with_smart_reload,
    validate_python_files,
)


def test_build_reexec_argv_handles_console_script_and_module() -> None:
    assert build_reexec_argv(
        argv=["/home/user/.local/bin/quartz", "web", "--reload", "--port", "8765"],
        executable="/opt/venv/bin/python",
    ) == ["/opt/venv/bin/python", "/home/user/.local/bin/quartz", "web", "--reload", "--port", "8765"]

    assert build_reexec_argv(
        argv=["/repo/src/quartz/__main__.py", "web", "--reload"],
        executable="/opt/venv/bin/python",
    ) == ["/opt/venv/bin/python", "-m", "quartz", "web", "--reload"]


def test_is_python_source_file_filters_non_py_and_ignored_dirs() -> None:
    assert is_python_source_file(Path("/repo/src/quartz/web/app.py")) is True
    assert is_python_source_file(Path("/repo/src/quartz/web/app.pyc")) is False
    assert is_python_source_file(Path("/repo/src/quartz/web/app.py.swp")) is False
    assert is_python_source_file(Path("/repo/src/quartz/web/__pycache__/app.py")) is False
    assert is_python_source_file(Path("/repo/.git/hooks/pre.py")) is False
    assert is_python_source_file(Path("/repo/.venv/lib/foo.py")) is False
    assert is_python_source_file(Path("/repo/.worktrees/feat/a.py")) is False


def test_validate_python_files_accepts_valid_and_deleted_rejects_syntax_error(tmp_path: Path) -> None:
    good = tmp_path / "good.py"
    good.write_text("x = 1 + 2\n", encoding="utf-8")
    missing = tmp_path / "deleted.py"

    ok, err = validate_python_files([good, missing])
    assert ok is True
    assert err is None

    bad = tmp_path / "bad.py"
    bad.write_text("def broken(:\n", encoding="utf-8")
    ok, err = validate_python_files([good, bad])
    assert ok is False
    assert err is not None
    assert "bad.py" in err


def test_has_active_turns_detects_running_or_finalizing_sessions() -> None:
    idle_manager = SimpleNamespace(
        all_sessions=lambda: [
            SimpleNamespace(turn_running=False, turn_finalizing=False),
        ]
    )
    assert has_active_turns(idle_manager) is False

    running_manager = SimpleNamespace(
        all_sessions=lambda: [
            SimpleNamespace(turn_running=False, turn_finalizing=False),
            SimpleNamespace(turn_running=True, turn_finalizing=False),
        ]
    )
    assert has_active_turns(running_manager) is True

    finalizing_manager = SimpleNamespace(
        all_sessions=lambda: [
            SimpleNamespace(turn_running=False, turn_finalizing=True),
        ]
    )
    assert has_active_turns(finalizing_manager) is True


async def test_smart_reloader_reloads_immediately_when_idle(tmp_path: Path) -> None:
    changed = tmp_path / "mod.py"
    changed.write_text("VALUE = 1\n", encoding="utf-8")
    reloaded = False

    async def _watch(_dirs: Iterable[Path], _stop: asyncio.Event) -> AsyncIterator[set[Path]]:
        yield {changed}
        await _stop.wait()

    def _on_reload() -> None:
        nonlocal reloaded
        reloaded = True

    reloader = SmartReloader(
        watch_dirs=[tmp_path],
        is_busy=lambda: False,
        on_reload=_on_reload,
        poll_interval=0.01,
        watcher_factory=_watch,
    )
    await asyncio.wait_for(reloader.run(), timeout=2.0)

    assert reloaded is True
    assert reloader.should_reexec is True


async def test_smart_reloader_defers_while_busy_then_reloads_when_idle(tmp_path: Path) -> None:
    changed = tmp_path / "mod.py"
    changed.write_text("VALUE = 2\n", encoding="utf-8")
    busy = True
    reloaded = asyncio.Event()

    async def _watch(_dirs: Iterable[Path], _stop: asyncio.Event) -> AsyncIterator[set[Path]]:
        yield {changed}
        await _stop.wait()

    reloader = SmartReloader(
        watch_dirs=[tmp_path],
        is_busy=lambda: busy,
        on_reload=reloaded.set,
        poll_interval=0.01,
        watcher_factory=_watch,
    )
    task = asyncio.create_task(reloader.run())

    await asyncio.sleep(0.05)
    assert reloader.reload_pending is True
    assert reloaded.is_set() is False
    assert reloader.should_reexec is False

    busy = False
    await asyncio.wait_for(task, timeout=2.0)

    assert reloaded.is_set() is True
    assert reloader.should_reexec is True


async def test_smart_reloader_skips_syntax_error_until_fixed(tmp_path: Path) -> None:
    changed = tmp_path / "mod.py"
    changed.write_text("def oops(:\n", encoding="utf-8")
    gate = asyncio.Event()
    reloaded = asyncio.Event()

    async def _watch(_dirs: Iterable[Path], _stop: asyncio.Event) -> AsyncIterator[set[Path]]:
        yield {changed}
        await gate.wait()
        yield {changed}
        await _stop.wait()

    reloader = SmartReloader(
        watch_dirs=[tmp_path],
        is_busy=lambda: False,
        on_reload=reloaded.set,
        poll_interval=0.01,
        watcher_factory=_watch,
    )
    task = asyncio.create_task(reloader.run())

    await asyncio.sleep(0.05)
    assert reloaded.is_set() is False
    assert reloader.should_reexec is False

    changed.write_text("def fixed():\n    return 1\n", encoding="utf-8")
    gate.set()
    await asyncio.wait_for(task, timeout=2.0)

    assert reloaded.is_set() is True
    assert reloader.should_reexec is True


async def test_smart_reloader_revalidates_before_deferred_reload(tmp_path: Path) -> None:
    changed = tmp_path / "mod.py"
    changed.write_text("VALUE = 1\n", encoding="utf-8")
    busy = True
    second_edit = asyncio.Event()
    third_edit = asyncio.Event()
    reloaded = asyncio.Event()

    async def _watch(_dirs: Iterable[Path], _stop: asyncio.Event) -> AsyncIterator[set[Path]]:
        yield {changed}
        await second_edit.wait()
        yield {changed}
        await third_edit.wait()
        yield {changed}
        await _stop.wait()

    reloader = SmartReloader(
        watch_dirs=[tmp_path],
        is_busy=lambda: busy,
        on_reload=reloaded.set,
        poll_interval=0.01,
        watcher_factory=_watch,
    )
    task = asyncio.create_task(reloader.run())

    await asyncio.sleep(0.04)
    assert reloader.reload_pending is True

    # Break syntax before the turn finishes.
    changed.write_text("def broken(:\n", encoding="utf-8")
    second_edit.set()
    await asyncio.sleep(0.04)

    busy = False
    await asyncio.sleep(0.05)
    assert reloaded.is_set() is False
    assert reloader.should_reexec is False

    # Now fix syntax; should reload immediately since idle.
    changed.write_text("VALUE = 2\n", encoding="utf-8")
    third_edit.set()
    await asyncio.wait_for(task, timeout=2.0)

    assert reloaded.is_set() is True
    assert reloader.should_reexec is True


async def test_smart_reloader_stop_cancels_cleanly_without_reexec(tmp_path: Path) -> None:
    changed = tmp_path / "mod.py"
    changed.write_text("VALUE = 1\n", encoding="utf-8")
    reloaded = False

    async def _watch(_dirs: Iterable[Path], _stop: asyncio.Event) -> AsyncIterator[set[Path]]:
        yield {changed}
        await _stop.wait()

    def _on_reload() -> None:
        nonlocal reloaded
        reloaded = True

    reloader = SmartReloader(
        watch_dirs=[tmp_path],
        is_busy=lambda: True,
        on_reload=_on_reload,
        poll_interval=0.01,
        watcher_factory=_watch,
    )
    task = asyncio.create_task(reloader.run())
    await asyncio.sleep(0.04)
    reloader.stop()
    await asyncio.wait_for(task, timeout=2.0)

    assert reloaded is False
    assert reloader.should_reexec is False


async def test_serve_with_smart_reload_stops_reloader_when_server_exits(tmp_path: Path) -> None:
    stopped = False

    class _FakeServer:
        def __init__(self) -> None:
            self.should_exit = False

        async def serve(self) -> None:
            await asyncio.sleep(0.03)

    async def _watch(_dirs: Iterable[Path], _stop: asyncio.Event) -> AsyncIterator[set[Path]]:
        nonlocal stopped
        await _stop.wait()
        stopped = True
        if False:
            yield set()

    server = _FakeServer()
    reloader = SmartReloader(
        watch_dirs=[tmp_path],
        is_busy=lambda: False,
        on_reload=lambda: setattr(server, "should_exit", True),
        poll_interval=0.01,
        watcher_factory=_watch,
    )
    await serve_with_smart_reload(server, reloader)

    assert stopped is True
    assert reloader.should_reexec is False


def test_web_cli_reload_flag_runs_smart_reloader_and_reexecs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    import quartz.cli.subcommands as subcommands
    import quartz.web.app as web_app
    import quartz.web.reloader as reloader_mod

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.delenv(RELOADED_ENV_VAR, raising=False)

    fake_app = SimpleNamespace(
        state=SimpleNamespace(manager=SimpleNamespace(all_sessions=list))
    )
    monkeypatch.setattr(web_app, "create_app", lambda **kwargs: fake_app)

    run_called = False
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("uvicorn.run should not be called")))

    class _FakeServer:
        def __init__(self, config: Any) -> None:
            self.config = config
            self.should_exit = False

        async def serve(self) -> None:
            return None

    monkeypatch.setattr(uvicorn, "Server", _FakeServer)

    async def _fake_serve(server: Any, reloader: SmartReloader) -> None:
        nonlocal run_called
        run_called = True
        reloader.should_reexec = True

    monkeypatch.setattr(reloader_mod, "serve_with_smart_reload", _fake_serve)

    execv_calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(subcommands.os, "execv", lambda exe, argv: execv_calls.append((exe, list(argv))))

    browser_opened = False
    monkeypatch.setattr(subcommands, "_open_browser_when_ready", lambda *a, **k: None)

    subcommands._handle_web_cli(["--cwd", str(tmp_path), "--port", "0", "--reload"])

    assert run_called is True
    assert len(execv_calls) == 1
    assert subcommands.os.environ.get(RELOADED_ENV_VAR) == "1"
    assert browser_opened is False


def test_web_cli_skips_opening_browser_after_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    import quartz.cli.subcommands as subcommands
    import quartz.web.app as web_app

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setenv(RELOADED_ENV_VAR, "1")

    monkeypatch.setattr(web_app, "create_app", lambda **kwargs: object())
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)

    opened: list[tuple[str, int]] = []
    monkeypatch.setattr(subcommands, "_open_browser_when_ready", lambda h, p: opened.append((h, p)))

    subcommands._handle_web_cli(["--cwd", str(tmp_path), "--port", "0", "--open"])

    assert opened == []
