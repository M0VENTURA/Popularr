"""Bounded, TTL-expiring in-process cache for provider responses.

Provider clients used plain ``dict`` caches that never expired and never
evicted, so every artist/album ever seen stayed resident for the lifetime of
the worker. ``TTLCache`` gives those caches one consistent bound:

* entries expire after ``ttl_seconds`` (monotonic clock);
* ``max_entries`` evicts the least-recently-used entry;
* a separate (shorter) ``negative_ttl_seconds`` can be used for misses;
* optional deep-copy on set/get for callers that mutate cached payloads.

When ``shared_namespace`` is set, entries are ALSO mirrored into the
cross-process SQLite store (``api_clients.musicbrainz_cache_store``): a local
miss is answered from the store (with the entry's remaining TTL) and every set
is written there, so the WebUI workers, the queue worker and the scan process
share one cache instead of each re-fetching the same provider payload. Without
a namespace (or the store unavailable) it is purely in-process.

Thread-safe and dependency-free.
"""

from __future__ import annotations

import copy
import json
import threading
import time
from collections import OrderedDict
from typing import Any

_MISSING = object()


class TTLCache:
    def __init__(
        self,
        max_entries: int = 1024,
        ttl_seconds: float = 3600.0,
        *,
        negative_ttl_seconds: float | None = None,
        deep_copy: bool = False,
        shared_namespace: str | None = None,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._ttl = max(0.0, float(ttl_seconds))
        self._negative_ttl = (
            max(0.0, float(negative_ttl_seconds))
            if negative_ttl_seconds is not None
            else None
        )
        self._deep_copy = bool(deep_copy)
        self._shared_namespace = str(shared_namespace or "")
        self._data: OrderedDict[Any, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def _now(self) -> float:
        return time.monotonic()

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, (expires, _v) in self._data.items() if expires <= now]
        for key in expired:
            self._data.pop(key, None)

    # -- shared mirror ----------------------------------------------------

    @staticmethod
    def _shared_key(key: Any) -> str | None:
        try:
            return json.dumps(key, sort_keys=True, separators=(",", ":"))
        except Exception:
            return None

    def _shared_read(self, key: Any) -> Any:
        if not self._shared_namespace:
            return _MISSING
        try:
            from api_clients import musicbrainz_cache_store as store
        except Exception:
            return _MISSING
        key_text = self._shared_key(key)
        if key_text is None:
            return _MISSING
        payload = store.get(self._shared_namespace, key_text)
        if not isinstance(payload, dict) or "v" not in payload:
            return _MISSING
        try:
            exp = float(payload.get("exp") or 0.0)
        except (TypeError, ValueError):
            return _MISSING
        now_wall = time.time()
        if exp <= now_wall:
            return _MISSING
        remaining = exp - now_wall
        value = payload.get("v")
        # Populate the local tier with the remaining TTL so repeat reads are free.
        now = self._now()
        with self._lock:
            self._prune_locked(now)
            self._data[key] = (now + remaining, value)
            self._data.move_to_end(key)
            while len(self._data) > self._max_entries:
                self._data.popitem(last=False)
        return value

    def _shared_write(self, key: Any, value: Any, ttl: float) -> None:
        if not self._shared_namespace:
            return
        try:
            from api_clients import musicbrainz_cache_store as store
        except Exception:
            return
        key_text = self._shared_key(key)
        if key_text is None:
            return
        try:
            store.set(
                self._shared_namespace,
                key_text,
                {"v": value, "exp": time.time() + float(ttl)},
                max_entries=self._max_entries,
            )
        except Exception:
            pass

    def _shared_delete(self, key: Any) -> None:
        if not self._shared_namespace:
            return
        try:
            from api_clients import musicbrainz_cache_store as store
        except Exception:
            return
        key_text = self._shared_key(key)
        if key_text is None:
            return
        try:
            store.delete(self._shared_namespace, key_text)
        except Exception:
            pass

    # -- cache API --------------------------------------------------------

    def get(self, key: Any, default: Any = None) -> Any:
        now = self._now()
        with self._lock:
            item = self._data.get(key)
            value: Any = _MISSING
            if item is not None:
                expires, stored = item
                if expires > now:
                    self._data.move_to_end(key)
                    value = stored
                else:
                    self._data.pop(key, None)
        if value is _MISSING:
            value = self._shared_read(key)
            if value is _MISSING:
                return default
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
        self._shared_write(key, stored, ttl)

    def pop(self, key: Any, default: Any = None) -> Any:
        with self._lock:
            item = self._data.pop(key, None)
        self._shared_delete(key)
        if item is None:
            return default
        return item[1]

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
        if self._shared_namespace:
            try:
                from api_clients import musicbrainz_cache_store as store

                store.clear(self._shared_namespace)
            except Exception:
                pass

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
