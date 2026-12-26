"""Slash-command and @file completion, independent of any TUI framework."""

from __future__ import annotations

import dataclasses
import os
import subprocess
import threading
import time
from collections.abc import Mapping
from pathlib import Path

_IGNORE_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
    ".next",
    "coverage",
    "vendor",
}


@dataclasses.dataclass(frozen=True)
class Completion:
    """One completion candidate and the text range it replaces."""

    value: str
    start: int
    display: str
    meta: str = ""


def _iter_git_files(cwd: Path, limit: int) -> list[str] | None:
    """Use `git ls-files` inside git repos to respect `.gitignore` and skip build dirs."""
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if proc.returncode != 0:
        return None
    results: list[str] = []
    for raw in proc.stdout.splitlines():
        rel = raw.strip()
        if rel:
            results.append(rel)
            if len(results) >= limit:
                break
    return sorted(results)


def _iter_workspace_files(cwd: Path, limit: int = 2000) -> list[str]:
    git_files = _iter_git_files(cwd, limit)
    if git_files is not None:
        return git_files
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


def _fuzzy_score(needle: str, candidate_low: str) -> int | None:
    """Return lower-is-better rank for *needle* in *candidate_low*, or None if no match."""
    basename = candidate_low.rsplit("/", 1)[-1]
    if basename.startswith(needle):
        return 0
    if needle in basename:
        return 1
    if needle in candidate_low:
        return 2
    # Subsequence match (e.g. "ndock" -> "native_dock.py")
    it = iter(candidate_low)
    if all(ch in it for ch in needle):
        return 3
    return None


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
        self._files_lower: list[tuple[str, str]] = []
        self._files_cache_ts: float = 0.0
        self._files_gen: int = 0
        self._last_file_query: tuple[int, str, list[tuple[str, str]]] | None = None
        self._skills_cache: dict[str, str] | None = None
        self._skills_cache_ts: float = 0.0
        self._skills_warming: bool = False
        # The workspace walk runs on the caller's thread on first use. The dock
        # calls complete() from event handlers, so that first walk (an
        # os.walk over the repo) would block the event loop. prewarm() moves it
        # to a daemon thread; the lock makes the scan single-flight and the
        # warm flag lets a completed prewarm skip duplicate threads.
        self._cache_lock = threading.Condition()
        self._warming = False

    def prewarm(self) -> None:
        """Start filling the file and skill caches on daemon threads, if not already warm.

        Safe to call repeatedly: a no-op while a warm is in flight or while the
        cache is still fresh.
        """
        now = time.monotonic()
        start_files = False
        start_skills = False
        with self._cache_lock:
            fresh_files = self._files_cache is not None and (now - self._files_cache_ts) < self._cache_ttl_s
            if not self._warming and not fresh_files:
                self._warming = True
                start_files = True
            if self.commands is None:
                fresh_skills = self._skills_cache is not None and (now - self._skills_cache_ts) < self._cache_ttl_s
                if not self._skills_warming and not fresh_skills:
                    self._skills_warming = True
                    start_skills = True
        if start_files:
            threading.Thread(target=self._scan_into_cache, daemon=True, name="quartz-completion-prewarm").start()
        if start_skills:
            threading.Thread(
                target=self._scan_skills_into_cache, daemon=True, name="quartz-skill-completion-prewarm"
            ).start()

    def _store_files_locked(self, files: list[str]) -> None:
        self._files_cache = files
        self._files_lower = [(rel, rel.lower()) for rel in files]
        self._files_cache_ts = time.monotonic()
        self._files_gen += 1
        self._last_file_query = None
        self._warming = False
        self._cache_lock.notify_all()

    def _scan_into_cache(self) -> None:
        try:
            files = _iter_workspace_files(self.cwd)
        except Exception:
            with self._cache_lock:
                self._warming = False
                self._cache_lock.notify_all()
            return
        with self._cache_lock:
            self._store_files_locked(files)

    def _workspace_files_indexed(self) -> tuple[int, list[tuple[str, str]]]:
        with self._cache_lock:
            if self._files_cache is not None:
                if (time.monotonic() - self._files_cache_ts) < self._cache_ttl_s:
                    return self._files_gen, self._files_lower
                # Stale-while-revalidate: serve the old listing now and refresh
                # in the background instead of stalling the caller on a rescan.
                if not self._warming:
                    self._warming = True
                    threading.Thread(
                        target=self._scan_into_cache, daemon=True, name="quartz-completion-refresh"
                    ).start()
                return self._files_gen, self._files_lower
            if self._warming:
                # A prewarm is already scanning; rather than pile on a second
                # walk, wait for that one to land, then serve from the cache.
                while self._files_cache is None and self._warming:
                    self._cache_lock.wait(timeout=0.05)
                if self._files_cache is not None:
                    return self._files_gen, self._files_lower
            # Cold cache and nothing warming: scan inline (the pre-thread path).
            files = _iter_workspace_files(self.cwd)
            self._store_files_locked(files)
            return self._files_gen, self._files_lower

    def _workspace_files(self) -> list[str]:
        self._workspace_files_indexed()
        with self._cache_lock:
            return self._files_cache or []

    def _scan_skills_into_cache(self) -> None:
        try:
            from quartz.core.prompt import skill_slash_commands

            skills = skill_slash_commands(cwd=self.cwd)
        except Exception:
            with self._cache_lock:
                self._skills_warming = False
                self._cache_lock.notify_all()
            return
        with self._cache_lock:
            self._skills_cache = skills
            self._skills_cache_ts = time.monotonic()
            self._skills_warming = False
            self._cache_lock.notify_all()

    def _skill_commands(self) -> dict[str, str]:
        now = time.monotonic()
        with self._cache_lock:
            if self._skills_cache is not None:
                if (now - self._skills_cache_ts) < self._cache_ttl_s:
                    return self._skills_cache
                # Stale-while-revalidate: serve cached skills and refresh off-thread.
                if not self._skills_warming:
                    self._skills_warming = True
                    threading.Thread(
                        target=self._scan_skills_into_cache,
                        daemon=True,
                        name="quartz-skill-completion-refresh",
                    ).start()
                return self._skills_cache
            if self._skills_warming:
                # Don't block or duplicate an in-flight prewarm scan.
                return {}
            self._skills_warming = True
        self._scan_skills_into_cache()
        with self._cache_lock:
            return self._skills_cache or {}

    def _resolve_command_entries(self) -> list[tuple[str, str, str]]:
        if self.commands is not None:
            return [(cmd, cmd, desc) for cmd, desc in self.commands.items()]
        from quartz.core.commands import COMMAND_REGISTRY

        entries = COMMAND_REGISTRY.to_completion_entries()
        builtin_lower = {name.lower() for name, _, _ in entries}
        skills = self._skill_commands()
        for name, desc in skills.items():
            if name.lower() not in builtin_lower:
                entries.append((name, name, desc))
        return entries

    def _complete_command_args(self, cmd_token: str, arg_prefix: str) -> list[Completion]:
        if self.commands is not None:
            return []
        from quartz.core.commands import COMMAND_REGISTRY

        matches = COMMAND_REGISTRY.complete_args(cmd_token, arg_prefix)
        start = len(cmd_token) + 1
        return [Completion(value=arg, start=start, display=arg, meta=desc) for arg, desc in matches]

    def _filter_files(self, needle: str) -> list[tuple[str, str]]:
        gen, indexed = self._workspace_files_indexed()
        if not needle:
            return indexed
        last = self._last_file_query
        if last is not None and last[0] == gen and last[1] == needle:
            return last[2]
        pool = last[2] if (last is not None and last[0] == gen and last[1] and last[1] in needle) else indexed
        ranked: list[tuple[int, int, str, str]] = []
        for rel, low in pool:
            score = _fuzzy_score(needle, low)
            if score is not None:
                ranked.append((score, len(rel), rel, low))
        ranked.sort(key=lambda row: (row[0], row[1], row[2]))
        matches = [(rel, low) for _, _, rel, low in ranked]
        self._last_file_query = (gen, needle, matches)
        return matches

    def complete(self, text_before_cursor: str) -> list[Completion]:
        """Return completions for the text left of the cursor, in display order."""
        if text_before_cursor.startswith("/"):
            if " " not in text_before_cursor:
                entries = self._resolve_command_entries()
                prefix = text_before_cursor.lower()
                return [
                    Completion(value=name, start=0, display=display, meta=desc)
                    for name, display, desc in entries
                    if name.lower().startswith(prefix)
                ]
            cmd_token, rest = text_before_cursor.split(" ", 1)
            if " " not in rest and not rest.startswith("@"):
                arg_matches = self._complete_command_args(cmd_token, rest)
                if arg_matches:
                    return arg_matches

        if not text_before_cursor or text_before_cursor[-1].isspace():
            return []
        word_idx = len(text_before_cursor) - 1
        while word_idx >= 0 and not text_before_cursor[word_idx].isspace():
            word_idx -= 1
        word = text_before_cursor[word_idx + 1 :]
        if not word.startswith("@"):
            return []
        needle = word[1:].lower()
        start = word_idx + 1
        return [Completion(value=f"@{rel}", start=start, display=rel) for rel, _low in self._filter_files(needle)]
