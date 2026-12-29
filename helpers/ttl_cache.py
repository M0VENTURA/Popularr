"""Bounded, TTL-expiring in-process cache for provider responses.

Provider clients used plain ``dict`` caches that never expired and never
evicted, so every artist/album ever seen stayed resident for the lifetime of
the worker. ``TTLCache`` gives those caches one consistent bound:

* entries expire after ``ttl_seconds`` (monotonic clock);
* ``max_entries`` evicts the least-recently-used entry;
* a separate (shorter) ``negative_ttl_seconds`` can be used for misses;
* optional deep-copy on set/get for callers that mutate cached payloads.

Thread-safe and dependency-free.
"""

from __future__ import annotations

import copy
import threading
import time
from collections import OrderedDict
from typing import Any


class TTLCache:
    def __init__(
        self,
        max_entries: int = 1024,
        ttl_seconds: float = 3600.0,
        *,
        negative_ttl_seconds: float | None = None,
        deep_copy: bool = False,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._ttl = max(0.0, float(ttl_seconds))
        self._negative_ttl = (
            max(0.0, float(negative_ttl_seconds))
            if negative_ttl_seconds is not None
            else None
        )
        self._deep_copy = bool(deep_copy)
        self._data: OrderedDict[Any, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def _now(self) -> float:
        return time.monotonic()

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, (expires, _v) in self._data.items() if expires <= now]
        for key in expired:
            self._data.pop(key, None)

    def get(self, key: Any, default: Any = None) -> Any:
        now = self._now()
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return default
            expires, value = item
            if expires <= now:
                self._data.pop(key, None)
                return default
            self._data.move_to_end(key)
        return copy.deepcopy(value) if self._deep_copy else value

    def contains(self, key: Any) -> bool:
        return self.get(key, self) is not self

    def set(
        self,
        key: Any,
        value: Any,
        *,
        ttl_seconds: float | None = None,
        negative: bool = False,
    ) -> None:
        if ttl_seconds is None:
            if negative and self._negative_ttl is not None:
                ttl = self._negative_ttl
            else:
                ttl = self._ttl
        else:
            ttl = max(0.0, float(ttl_seconds))
        if ttl <= 0.0:
            self.pop(key)
            return
        now = self._now()
        stored = copy.deepcopy(value) if self._deep_copy else value
        with self._lock:
            self._prune_locked(now)
            self._data[key] = (now + ttl, stored)
            self._data.move_to_end(key)
            while len(self._data) > self._max_entries:
                self._data.popitem(last=False)

    def pop(self, key: Any, default: Any = None) -> Any:
        with self._lock:
            item = self._data.pop(key, None)
        if item is None:
            return default
        return item[1]

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def prune(self) -> int:
        now = self._now()
        with self._lock:
            before = len(self._data)
            self._prune_locked(now)
            return before - len(self._data)

    def __contains__(self, key: Any) -> bool:
        return self.contains(key)

    def __len__(self) -> int:
        now = self._now()
        with self._lock:
            self._prune_locked(now)
            return len(self._data)
