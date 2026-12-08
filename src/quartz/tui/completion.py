"""Slash-command and @file completion, independent of any TUI framework."""

from __future__ import annotations

import dataclasses
import os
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

    def _workspace_files(self) -> list[str]:
        now = time.monotonic()
        if self._files_cache is None or (now - self._files_cache_ts) >= self._cache_ttl_s:
            self._files_cache = _iter_workspace_files(self.cwd)
            self._files_cache_ts = now
        return self._files_cache

    def complete(self, text_before_cursor: str) -> list[Completion]:
        """Return completions for the text left of the cursor, in display order."""
        commands = self.commands
        if commands is None:
            from quartz.core.commands import COMMAND_REGISTRY

            commands = COMMAND_REGISTRY.to_completion_dict()
        if text_before_cursor.startswith("/") and " " not in text_before_cursor:
            prefix = text_before_cursor.lower()
            return [
                Completion(value=cmd, start=0, display=cmd, meta=desc)
                for cmd, desc in commands.items()
                if cmd.startswith(prefix)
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
