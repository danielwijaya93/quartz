"""Small shared atomic file I/O helpers."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any


@contextlib.contextmanager
def _file_lock(lock_path: Path) -> Generator[None]:
    """Acquire an exclusive cross-process advisory lock on *lock_path*."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def atomic_update_json[T](
    path: Path,
    mutator: Callable[[dict[str, Any]], T],
    *,
    mode: int | None = 0o600,
    write_if: Callable[[T], bool] | None = None,
) -> T:
    """Lock, read, mutate, and atomically write a JSON object file.

    Distinguishes a missing file (initialized to ``{}``) from an unreadable or
    corrupt existing file (raises so callers never silently wipe stored data).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.parent / f".{path.name}.lock"
    with _file_lock(lock_path):
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            data: dict[str, Any] = {}
        else:
            loaded = json.loads(raw)
            if not isinstance(loaded, dict):
                raise ValueError(f"Expected JSON object in {path}, got {type(loaded).__name__}")
            data = loaded
        result = mutator(data)
        if write_if is None or write_if(result):
            atomic_write_json(path, data, mode=mode)
        return result


def atomic_write_json(
    path: Path,
    data: Any,
    *,
    mode: int | None = 0o600,
) -> Path:
    """Atomically write *data* as pretty-printed JSON with fsync and optional chmod."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            if mode is not None:
                with contextlib.suppress(OSError):
                    os.chmod(tmp_path, mode)
            tmp.write(json.dumps(data, indent=2) + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise
    return path
