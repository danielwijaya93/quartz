"""Reader/writer for the dock input history, byte-compatible with prompt_toolkit's FileHistory."""

from __future__ import annotations

import datetime
from pathlib import Path


class FileHistory:
    """Append-only input history with the same on-disk format prompt_toolkit used.

    Entries are separated by `# <timestamp>` lines and each line of the entry is
    prefixed with `+`, so existing `~/.quartz/history` files keep working.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._strings: list[str] = []
        self._loaded = False

    def load(self) -> list[str]:
        """Return stored entries newest-first."""
        if self._loaded:
            return self._strings
        strings: list[str] = []
        lines: list[str] = []
        if self.path.exists():
            with self.path.open("rb") as fh:
                for line_bytes in fh:
                    line = line_bytes.decode("utf-8", errors="replace")
                    if line.startswith("+"):
                        lines.append(line[1:])
                    else:
                        if lines:
                            strings.append("".join(lines)[:-1])
                        lines = []
                if lines:
                    strings.append("".join(lines)[:-1])
        self._strings = strings[::-1]
        self._loaded = True
        return self._strings

    def append(self, text: str) -> None:
        if not text:
            return
        self.load()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("ab") as fh:
            fh.write(f"\n# {datetime.datetime.now()}\n".encode())
            for line in text.split("\n"):
                fh.write(f"+{line}\n".encode("utf-8", errors="replace"))
        self._strings.insert(0, text)
        self._loaded = True
