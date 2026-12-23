"""Minimal stdlib .env loader (replaces ``python-dotenv`` with zero import overhead)."""

from __future__ import annotations

import os
import re
from pathlib import Path

_DOTENV_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
_DOTENV_ESCAPE_RE = re.compile(r'\\([nrt"\\])')


def parse_and_load_dotenv(path: Path) -> None:
    """Parse one .env file and populate ``os.environ`` without overriding existing keys."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") and len(line) > 7:
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            quote = val[0]
            val = val[1:-1]
            if quote == '"':
                val = _DOTENV_ESCAPE_RE.sub(lambda m: _DOTENV_ESCAPES[m.group(1)], val)
        else:
            hash_idx = val.find(" #")
            if hash_idx != -1:
                val = val[:hash_idx].rstrip()
        os.environ.setdefault(key, val)


def load_env_files() -> None:
    """Load ``~/.quartz/.env`` then the nearest upward ``.env`` without overriding env vars."""
    quartz_env = Path.home() / ".quartz" / ".env"
    if quartz_env.is_file():
        parse_and_load_dotenv(quartz_env)
    cur = Path.cwd()
    for directory in (cur, *cur.parents):
        candidate = directory / ".env"
        if candidate.is_file():
            if candidate != quartz_env:
                parse_and_load_dotenv(candidate)
            break
