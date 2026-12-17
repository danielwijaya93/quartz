"""Slash-command and @file completion, independent of any TUI framework."""

from __future__ import annotations

import dataclasses
import os
import threading
import time
from collections.abc import Mapping
from pathlib import Path

_IGNORE_DIRS = {".git", ".venv", "__pycache__", "node_modules", ".pytest_cache", ".mypy_cache"}


@dataclasses.dataclass(frozen=True)
class Completion:
    """One completion candidate and the text range it replaces."""

    value: str
    start: int
    display: str
    meta: str = ""


def _iter_workspace_files(cwd: Path, limit: int = 500) -> list[str]:
    results: list[str] = []
    for root, dirs, files in os.walk(cwd):
        dirs[:] = sorted(d for d in dirs if d not in _IGNORE_DIRS and not d.startswith("."))
        rel_root = Path(root).relative_to(cwd)
        for fname in sorted(files):
            rel = str(rel_root / fname) if str(rel_root) != "." else fname
            results.append(rel)
            if len(results) >= limit:
                return results
    return results


class CompletionEngine:
    """Completes `/commands` at line start and `@path` mentions on the current word."""

    def __init__(
        self,
        cwd: Path,
        commands: Mapping[str, str] | None = None,
        *,
        cache_ttl_s: float = 5.0,
    ) -> None:
        self.cwd = cwd.resolve()
        self.commands = commands
        self._cache_ttl_s = cache_ttl_s
        self._files_cache: list[str] | None = None
        self._files_cache_ts: float = 0.0
        self._skills_cache: dict[str, str] | None = None
        self._skills_cache_ts: float = 0.0
        # The workspace walk runs on the caller's thread on first use. The dock
        # calls complete() from Textual event handlers, so that first walk (an
        # os.walk over the repo) would block the event loop. prewarm() moves it
        # to a daemon thread; the lock makes the scan single-flight and the
        # warm flag lets a completed prewarm skip duplicate threads.
        self._cache_lock = threading.Condition()
        self._warming = False

    def prewarm(self) -> None:
        """Start filling the file cache on a daemon thread, if not already warm.

        Safe to call repeatedly: a no-op while a warm is in flight or while the
        cache is still fresh.
        """
        with self._cache_lock:
            fresh = self._files_cache is not None and (time.monotonic() - self._files_cache_ts) < self._cache_ttl_s
            if self._warming or fresh:
                return
            self._warming = True
        threading.Thread(target=self._scan_into_cache, daemon=True, name="quartz-completion-prewarm").start()

    def _scan_into_cache(self) -> None:
        files = _iter_workspace_files(self.cwd)
        with self._cache_lock:
            self._files_cache = files
            self._files_cache_ts = time.monotonic()
            self._warming = False
            self._cache_lock.notify_all()

    def _workspace_files(self) -> list[str]:
        with self._cache_lock:
            if self._files_cache is not None:
                if (time.monotonic() - self._files_cache_ts) < self._cache_ttl_s:
                    return self._files_cache
                # Stale-while-revalidate: serve the old listing now and refresh
                # in the background instead of stalling the caller on a rescan.
                if not self._warming:
                    self._warming = True
                    threading.Thread(
                        target=self._scan_into_cache, daemon=True, name="quartz-completion-refresh"
                    ).start()
                return self._files_cache
            if self._warming:
                # A prewarm is already scanning; rather than pile on a second
                # walk, wait for that one to land, then serve from the cache.
                while self._files_cache is None and self._warming:
                    self._cache_lock.wait(timeout=0.05)
                if self._files_cache is not None:
                    return self._files_cache
            # Cold cache and nothing warming: scan inline (the pre-thread path).
            files = _iter_workspace_files(self.cwd)
            self._files_cache = files
            self._files_cache_ts = time.monotonic()
            self._warming = False
            self._cache_lock.notify_all()
            return self._files_cache

    def _skill_commands(self) -> dict[str, str]:
        now = time.monotonic()
        if self._skills_cache is not None and (now - self._skills_cache_ts) < self._cache_ttl_s:
            return self._skills_cache
        from quartz.core.prompt import skill_slash_commands

        skills = skill_slash_commands(cwd=self.cwd)
        self._skills_cache = skills
        self._skills_cache_ts = now
        return skills

    def complete(self, text_before_cursor: str) -> list[Completion]:
        """Return completions for the text left of the cursor, in display order."""
        commands = self.commands
        if commands is None:
            from quartz.core.commands import COMMAND_REGISTRY

            builtins = COMMAND_REGISTRY.to_completion_dict()
            builtin_lower = {k.lower() for k in builtins}
            skills = self._skill_commands()
            commands = {
                **builtins,
                **{k: v for k, v in skills.items() if k.lower() not in builtin_lower},
            }
        if text_before_cursor.startswith("/") and " " not in text_before_cursor:
            prefix = text_before_cursor.lower()
            return [
                Completion(value=cmd, start=0, display=cmd, meta=desc)
                for cmd, desc in commands.items()
                if cmd.lower().startswith(prefix)
            ]

        stripped = text_before_cursor.rstrip()
        if not stripped:
            return []
        word_start = text_before_cursor.rfind(" ", 0, len(stripped))
        word = text_before_cursor[word_start + 1 :]
        if not word.startswith("@"):
            return []
        needle = word[1:].lower()
        start = len(text_before_cursor) - len(word)
        return [
            Completion(value=f"@{rel}", start=start, display=rel)
            for rel in self._workspace_files()
            if needle in rel.lower()
        ]
