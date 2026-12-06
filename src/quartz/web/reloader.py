"""Smart hot reloader for `quartz web --reload`.

Watches the `quartz` Python package for `.py` edits, verifies changed files compile
before tearing down the running server, and defers restarts while any web session
has an active turn so in-flight work is never interrupted.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, Protocol

import quartz

logger = logging.getLogger("uvicorn.error")

RELOADED_ENV_VAR = "_QUARTZ_WEB_RELOADED"

_IGNORED_DIR_NAMES = frozenset(
    {
        "__pycache__",
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        ".worktrees",
        "node_modules",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)

WatcherFactory = Callable[[Sequence[Path], asyncio.Event], AsyncIterator[set[Path]]]


class _Serveable(Protocol):
    should_exit: bool

    async def serve(self) -> Any: ...


def default_reload_dir() -> Path:
    """Return the root directory of the installed `quartz` package."""
    return Path(quartz.__file__).resolve().parent


def build_reexec_argv(
    argv: Sequence[str] | None = None,
    executable: str | None = None,
) -> list[str]:
    """Build an `os.execv` argument vector preserving the original invocation."""
    args = list(sys.argv if argv is None else argv)
    exe = sys.executable if executable is None else executable
    if args and Path(args[0]).name == "__main__.py":
        return [exe, "-m", "quartz", *args[1:]]
    return [exe, *args]


def is_python_source_file(path: Path) -> bool:
    """Return True for non-ignored `.py` source files."""
    if path.suffix != ".py":
        return False
    return not any(part in _IGNORED_DIR_NAMES for part in path.parts)


def validate_python_files(paths: Iterable[Path]) -> tuple[bool, str | None]:
    """Check that every still-existing changed `.py` file compiles cleanly."""
    for path in paths:
        if not path.exists():
            continue
        try:
            source = path.read_text(encoding="utf-8")
            compile(source, str(path), "exec")
        except (SyntaxError, ValueError, OSError) as exc:
            return False, f"{path}: {exc}"
    return True, None


def has_active_turns(manager: Any) -> bool:
    """Return True if any live WebSession is currently running or finalizing a turn."""
    if manager is None or not hasattr(manager, "all_sessions"):
        return False
    for ws in manager.all_sessions():
        if getattr(ws, "turn_running", False) or getattr(ws, "turn_finalizing", False):
            return True
    return False


async def _default_watch(
    watch_dirs: Sequence[Path],
    stop_event: asyncio.Event,
    *,
    debounce_ms: int = 500,
) -> AsyncIterator[set[Path]]:
    """Yield batches of changed `.py` paths using `watchfiles.awatch`."""
    from watchfiles import awatch

    def _watch_filter(_change: Any, path_str: str) -> bool:
        return is_python_source_file(Path(path_str))

    async for changes in awatch(
        *(str(d) for d in watch_dirs),
        watch_filter=_watch_filter,
        debounce=debounce_ms,
        stop_event=stop_event,
    ):
        paths = {Path(path_str) for _, path_str in changes if is_python_source_file(Path(path_str))}
        if paths:
            yield paths


class SmartReloader:
    """Watches `.py` files and triggers a graceful server exit once idle."""

    def __init__(
        self,
        *,
        watch_dirs: Sequence[Path],
        is_busy: Callable[[], bool],
        on_reload: Callable[[], None],
        poll_interval: float = 0.25,
        debounce_ms: int = 500,
        watcher_factory: WatcherFactory | None = None,
    ) -> None:
        self._watch_dirs = [p.resolve() for p in watch_dirs]
        self._is_busy = is_busy
        self._on_reload = on_reload
        self._poll_interval = poll_interval
        self._debounce_ms = debounce_ms
        self._watcher_factory = watcher_factory
        self._stop_event = asyncio.Event()
        self._changed_files: set[Path] = set()
        self._waiter_task: asyncio.Task[None] | None = None
        self.reload_pending = False
        self.should_reexec = False

    def stop(self) -> None:
        """Signal the watcher loop and any deferred waiter to stop cleanly."""
        self._stop_event.set()
        if self._waiter_task is not None and not self._waiter_task.done():
            self._waiter_task.cancel()

    def _trigger_reload(self, reason: str) -> None:
        if self._stop_event.is_set() or self.should_reexec:
            return
        logger.info("%s", reason)
        self.should_reexec = True
        self.reload_pending = False
        self._stop_event.set()
        self._on_reload()

    async def _wait_until_idle(self) -> None:
        try:
            while not self._stop_event.is_set():
                if not self._is_busy():
                    ok, err = await asyncio.to_thread(validate_python_files, list(self._changed_files))
                    if not ok:
                        logger.warning("Skipping deferred reload due to syntax error: %s", err)
                        self.reload_pending = False
                        return
                    self._trigger_reload("Active turn(s) finished; reloading quartz web...")
                    return
                await asyncio.sleep(self._poll_interval)
        except asyncio.CancelledError:
            return

    def _format_changed(self, paths: Iterable[Path]) -> str:
        names = sorted({p.name for p in paths})
        if len(names) <= 3:
            return ", ".join(names)
        return f"{', '.join(names[:3])} (+{len(names) - 3} more)"

    async def run(self) -> None:
        """Watch for `.py` changes until a reload triggers or `stop()` is called."""
        stream = (
            self._watcher_factory(self._watch_dirs, self._stop_event)
            if self._watcher_factory is not None
            else _default_watch(self._watch_dirs, self._stop_event, debounce_ms=self._debounce_ms)
        )
        try:
            async for batch in stream:
                if self._stop_event.is_set():
                    break
                py_paths = {p for p in batch if is_python_source_file(p)}
                if not py_paths:
                    continue
                self._changed_files.update(py_paths)
                ok, err = await asyncio.to_thread(validate_python_files, list(self._changed_files))
                if not ok:
                    logger.warning("Skipping reload due to syntax error: %s", err)
                    self.reload_pending = False
                    if self._waiter_task is not None and not self._waiter_task.done():
                        self._waiter_task.cancel()
                    continue

                summary = self._format_changed(self._changed_files)
                if not self._is_busy():
                    self._trigger_reload(f"Detected Python changes ({summary}); reloading quartz web...")
                    break

                if not self.reload_pending:
                    logger.info(
                        "Detected Python changes (%s); deferring reload until active turn(s) finish...",
                        summary,
                    )
                self.reload_pending = True
                if self._waiter_task is None or self._waiter_task.done():
                    self._waiter_task = asyncio.create_task(self._wait_until_idle())
        finally:
            if self._waiter_task is not None and not self._waiter_task.done():
                self._waiter_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._waiter_task


async def serve_with_smart_reload(server: _Serveable, reloader: SmartReloader) -> None:
    """Run a uvicorn `Server` alongside `SmartReloader` and stop the reloader on exit."""
    watcher_task = asyncio.create_task(reloader.run())
    try:
        await server.serve()
    finally:
        reloader.stop()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher_task
