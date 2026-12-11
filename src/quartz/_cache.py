"""Minimal stdlib TTL cache (replaces external ``cachetools.TTLCache``)."""

from __future__ import annotations

import time
from typing import Any


class TTLCache[K, V]:
    """Bounded dict with per-entry monotonic TTL expiration."""

    __slots__ = ("_data", "maxsize", "ttl")

    def __init__(self, maxsize: int, ttl: float) -> None:
        self.maxsize = max(1, int(maxsize))
        self.ttl = float(ttl)
        self._data: dict[K, tuple[float, V]] = {}

    def _evict_expired(self, now: float) -> None:
        expired = [k for k, (exp, _) in self._data.items() if exp <= now]
        for k in expired:
            del self._data[k]

    def get(self, key: K, default: Any = None) -> Any:
        entry = self._data.get(key)
        if entry is None:
            return default
        exp, val = entry
        if exp <= time.monotonic():
            del self._data[key]
            return default
        return val

    def __getitem__(self, key: K) -> V:
        entry = self._data.get(key)
        if entry is None:
            raise KeyError(key)
        exp, val = entry
        if exp <= time.monotonic():
            del self._data[key]
            raise KeyError(key)
        return val

    def __setitem__(self, key: K, value: V) -> None:
        now = time.monotonic()
        if key in self._data:
            del self._data[key]
        elif len(self._data) >= self.maxsize:
            self._evict_expired(now)
            while len(self._data) >= self.maxsize:
                del self._data[next(iter(self._data))]
        self._data[key] = (now + self.ttl, value)

    def __contains__(self, key: object) -> bool:
        entry = self._data.get(key)  # type: ignore[arg-type]
        if entry is None:
            return False
        if entry[0] <= time.monotonic():
            self._data.pop(key, None)  # type: ignore[arg-type]
            return False
        return True

    def setdefault(self, key: K, default: V) -> V:
        entry = self._data.get(key)
        if entry is not None and entry[0] > time.monotonic():
            return entry[1]
        self[key] = default
        return default

    def pop(self, key: K, *default: Any) -> Any:
        entry = self._data.pop(key, None)
        if entry is None:
            if default:
                return default[0]
            raise KeyError(key)
        exp, val = entry
        if exp <= time.monotonic():
            if default:
                return default[0]
            raise KeyError(key)
        return val

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        self._evict_expired(time.monotonic())
        return len(self._data)
