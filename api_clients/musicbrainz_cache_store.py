"""Cross-process backing store for the MusicBrainz lookup caches.

WHY THIS EXISTS
---------------
The caches in ``api_clients.musicbrainz_http`` (``_RECORDING_DETAIL_CACHE``,
``_RELEASE_DETAIL_CACHE``, ``_ETAG_CACHE`` …) are process-local LRUs.  The app
runs several Hypercorn workers plus the queue worker plus the scan process, so
each of them re-fetched the same release / recording / release-group: in the
reported log one ``release/{mbid}`` was fetched by three components and the
same ``recording/{mbid}`` by ``track_stage``, ``single_detection_service`` and
``_recording_genres``.

This module is a tiny SQLite database in the shared state directory
(``SCAN_STATE_DIR``) that every process on the host opens:

* ``mb_cache``    — the cached MusicBrainz payloads, keyed by
  ``(namespace, cache_key)`` with a wall-clock ``updated_at``.
* ``mb_counters`` — monotonic counters shared by every process (lookup outcomes
  and breaker activity) so the per-scan summary line is a true total instead of
  one process's slice.

It is deliberately best-effort: if SQLite or the state directory cannot be
used, reads miss and writes are ignored and the in-memory LRUs keep working
exactly as before.

Values are the same JSON-serialisable objects the LRUs already store.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Iterable

_LOCK = threading.Lock()
_CONN: sqlite3.Connection | None = None
_DISABLED = False
_SET_COUNTS: dict[str, int] = {}
_GLOBAL_SETS = 0
_PRUNE_EVERY = 64
_DB_FILE = "musicbrainz_cache.sqlite3"
_ENV_DB = "MUSICBRAINZ_CACHE_DB"
_ENV_MAX_BYTES = "MUSICBRAINZ_CACHE_MAX_BYTES"
#: Rows nobody has read or rewritten for this long are dropped by maintenance —
#: the read paths apply their own (shorter) TTLs; this only stops the file
#: growing with entries that can never be served again.
_DEFAULT_MAX_ENTRY_AGE_SECONDS = 24 * 3600.0
#: Total payload budget for the store (env-overridable). When exceeded,
#: maintenance deletes the least-recently-updated rows until it fits.
_DEFAULT_MAX_TOTAL_BYTES = 256 * 1024 * 1024


def db_path() -> str:
    override = str(os.environ.get(_ENV_DB) or "").strip()
    if override:
        return override
    try:
        from helpers.config_helpers import get_state_directory

        base = get_state_directory()
    except Exception:
        base = os.environ.get("SCAN_STATE_DIR", "/state")
    return os.path.join(base, _DB_FILE)


def _max_entry_age_seconds() -> float:
    try:
        return float(_DEFAULT_MAX_ENTRY_AGE_SECONDS)
    except Exception:
        return _DEFAULT_MAX_ENTRY_AGE_SECONDS


def _max_total_bytes() -> int:
    raw = str(os.environ.get(_ENV_MAX_BYTES) or "").strip()
    if raw:
        try:
            return max(0, int(float(raw)))
        except Exception:
            pass
    return _DEFAULT_MAX_TOTAL_BYTES


def _connection() -> sqlite3.Connection | None:
    global _CONN, _DISABLED
    if _DISABLED:
        return None
    if _CONN is not None:
        return _CONN
    try:
        path = db_path()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(path, timeout=5.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        # auto_vacuum can only be changed before a table exists (or with a
        # VACUUM): convert an existing store once so incremental_vacuum can
        # return the space freed by maintenance to the filesystem.
        try:
            auto_vacuum = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0] or 0)
            if auto_vacuum != 2:
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                conn.execute("VACUUM")
        except Exception:
            pass
        conn.execute(
            "CREATE TABLE IF NOT EXISTS mb_cache ("
            "  namespace TEXT NOT NULL,"
            "  cache_key TEXT NOT NULL,"
            "  value TEXT NOT NULL,"
            "  updated_at REAL NOT NULL,"
            "  PRIMARY KEY (namespace, cache_key)"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS mb_counters ("
            "  name TEXT PRIMARY KEY,"
            "  value INTEGER NOT NULL"
            ")"
        )
        conn.commit()
        _CONN = conn
        return conn
    except Exception:
        _DISABLED = True
        return None


def get(
    namespace: str, cache_key: str, *, max_age_seconds: float | None = None
) -> Any:
    if not namespace or not cache_key:
        return None
    with _LOCK:
        conn = _connection()
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT value, updated_at FROM mb_cache "
                "WHERE namespace = ? AND cache_key = ?",
                (namespace, cache_key),
            ).fetchone()
        except Exception:
            return None
    if not row:
        return None
    if max_age_seconds is not None and max_age_seconds > 0:
        try:
            if (time.time() - float(row[1])) > float(max_age_seconds):
                return None
        except Exception:
            return None
    try:
        return json.loads(row[0])
    except Exception:
        return None


def set(  # noqa: A001 - mirrors the cache API
    namespace: str, cache_key: str, value: Any, *, max_entries: int = 0
) -> None:
    global _GLOBAL_SETS
    if not namespace or not cache_key:
        return
    try:
        encoded = json.dumps(value)
    except Exception:
        return
    should_maintain = False
    with _LOCK:
        conn = _connection()
        if conn is None:
            return
        try:
            conn.execute(
                "INSERT INTO mb_cache (namespace, cache_key, value, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(namespace, cache_key) DO UPDATE SET "
                "  value = excluded.value, updated_at = excluded.updated_at",
                (namespace, cache_key, encoded, time.time()),
            )
            count = _SET_COUNTS.get(namespace, 0) + 1
            _SET_COUNTS[namespace] = count
            if max_entries and count % _PRUNE_EVERY == 0:
                conn.execute(
                    "DELETE FROM mb_cache WHERE namespace = ? AND cache_key NOT IN ("
                    "  SELECT cache_key FROM mb_cache WHERE namespace = ?"
                    "  ORDER BY updated_at DESC LIMIT ?"
                    ")",
                    (namespace, namespace, int(max_entries)),
                )
            _GLOBAL_SETS += 1
            should_maintain = (_GLOBAL_SETS % _PRUNE_EVERY) == 0
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            return
    if should_maintain:
        try:
            maintenance()
        except Exception:
            pass


def delete(namespace: str, cache_key: str) -> None:
    """Remove one cached entry (TTLCache.pop mirrors here)."""
    if not namespace or not cache_key:
        return
    with _LOCK:
        conn = _connection()
        if conn is None:
            return
        try:
            conn.execute(
                "DELETE FROM mb_cache WHERE namespace = ? AND cache_key = ?",
                (namespace, cache_key),
            )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass


def clear(namespace: str) -> None:
    if not namespace:
        return
    with _LOCK:
        conn = _connection()
        if conn is None:
            return
        try:
            conn.execute("DELETE FROM mb_cache WHERE namespace = ?", (namespace,))
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass


def clear_all() -> int:
    """Drop every cached payload and counter (admin action / test isolation).

    Returns the number of cache rows removed. The file is not deleted: the
    connection stays open and a maintenance/vacuum cycle reclaims space.
    """
    with _LOCK:
        conn = _connection()
        if conn is None:
            return 0
        try:
            cur = conn.execute("DELETE FROM mb_cache")
            conn.execute("DELETE FROM mb_counters")
            conn.commit()
            return max(0, int(cur.rowcount or 0))
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            return 0


def maintenance(
    *,
    max_age_seconds: float | None = None,
    max_total_bytes: int | None = None,
) -> dict[str, int]:
    """Drop expired rows, enforce the total size budget, reclaim space.

    Returns ``{"removed_expired", "removed_budget", "vacuumed"}``.
    """
    age_limit = (
        _max_entry_age_seconds()
        if max_age_seconds is None
        else float(max_age_seconds)
    )
    budget = (
        _max_total_bytes() if max_total_bytes is None else int(max_total_bytes)
    )
    now = time.time()
    removed_expired = 0
    removed_budget = 0
    vacuumed = 0
    with _LOCK:
        conn = _connection()
        if conn is None:
            return {"removed_expired": 0, "removed_budget": 0, "vacuumed": 0}
        try:
            if age_limit > 0:
                cur = conn.execute(
                    "DELETE FROM mb_cache WHERE updated_at < ?",
                    (now - age_limit,),
                )
                removed_expired = max(0, int(cur.rowcount or 0))
            total = int(
                conn.execute(
                    "SELECT COALESCE(SUM(LENGTH(value)), 0) FROM mb_cache"
                ).fetchone()[0]
                or 0
            )
            if budget > 0 and total > budget:
                rows = conn.execute(
                    "SELECT rowid, LENGTH(value) FROM mb_cache "
                    "ORDER BY updated_at ASC"
                ).fetchall()
                excess = total - budget
                victim_ids: list[int] = []
                for rowid, size in rows:
                    victim_ids.append(int(rowid))
                    excess -= int(size or 0)
                    if excess <= 0:
                        break
                for start in range(0, len(victim_ids), 500):
                    chunk = victim_ids[start : start + 500]
                    if not chunk:
                        continue
                    placeholders = ",".join("?" * len(chunk))
                    conn.execute(
                        f"DELETE FROM mb_cache WHERE rowid IN ({placeholders})",
                        chunk,
                    )
                removed_budget = len(victim_ids)
            conn.commit()
            if removed_expired or removed_budget:
                try:
                    conn.execute("PRAGMA incremental_vacuum")
                    conn.commit()
                    vacuumed = 1
                except Exception:
                    pass
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            return {"removed_expired": 0, "removed_budget": 0, "vacuumed": 0}
    return {
        "removed_expired": removed_expired,
        "removed_budget": removed_budget,
        "vacuumed": vacuumed,
    }


def stats() -> dict[str, Any]:
    """Store totals, for diagnostics / tests."""
    with _LOCK:
        conn = _connection()
        if conn is None:
            return {"available": False, "entries": 0, "bytes": 0, "namespaces": {}}
        try:
            entries = int(
                conn.execute("SELECT COUNT(*) FROM mb_cache").fetchone()[0] or 0
            )
            total_bytes = int(
                conn.execute(
                    "SELECT COALESCE(SUM(LENGTH(value)), 0) FROM mb_cache"
                ).fetchone()[0]
                or 0
            )
            namespaces = {
                str(name): {"entries": int(count), "bytes": int(size or 0)}
                for name, count, size in conn.execute(
                    "SELECT namespace, COUNT(*), COALESCE(SUM(LENGTH(value)), 0) "
                    "FROM mb_cache GROUP BY namespace"
                ).fetchall()
            }
        except Exception:
            return {"available": True, "entries": 0, "bytes": 0, "namespaces": {}}
    return {
        "available": True,
        "entries": entries,
        "bytes": total_bytes,
        "namespaces": namespaces,
    }


# ---------------------------------------------------------------------------
# Shared counters (lookup outcomes / breaker activity)
# ---------------------------------------------------------------------------


def increment_many(names: Iterable[str], delta: int = 1) -> None:
    """Add ``delta`` to each counter in ONE transaction (best effort)."""
    keys = [str(name) for name in names if name]
    if not keys:
        return
    amount = int(delta)
    with _LOCK:
        conn = _connection()
        if conn is None:
            return
        try:
            conn.executemany(
                "INSERT INTO mb_counters (name, value) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET value = value + excluded.value",
                [(name, amount) for name in keys],
            )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass


def increment(name: str, delta: int = 1) -> None:
    increment_many([name], delta=delta)


def read_counters(prefix: str = "") -> dict[str, int]:
    prefix_text = str(prefix or "")
    with _LOCK:
        conn = _connection()
        if conn is None:
            return {}
        try:
            rows = conn.execute(
                "SELECT name, value FROM mb_counters "
                "WHERE substr(name, 1, ?) = ?",
                (len(prefix_text), prefix_text),
            ).fetchall()
        except Exception:
            return {}
    return {str(name): int(value or 0) for name, value in rows}


def reset_and_read_counters(prefix: str = "") -> dict[str, int]:
    """Return the counters under ``prefix`` and delete them."""
    prefix_text = str(prefix or "")
    with _LOCK:
        conn = _connection()
        if conn is None:
            return {}
        try:
            rows = conn.execute(
                "SELECT name, value FROM mb_counters "
                "WHERE substr(name, 1, ?) = ?",
                (len(prefix_text), prefix_text),
            ).fetchall()
            conn.execute(
                "DELETE FROM mb_counters WHERE substr(name, 1, ?) = ?",
                (len(prefix_text), prefix_text),
            )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                return {}
            return {}
    return {str(name): int(value or 0) for name, value in rows}


def reset_for_tests() -> None:
    """Close the connection and forget the disabled flag (tests only)."""
    global _CONN, _DISABLED, _GLOBAL_SETS
    with _LOCK:
        if _CONN is not None:
            try:
                _CONN.close()
            except Exception:
                pass
        _CONN = None
        _DISABLED = False
        _SET_COUNTS.clear()
        _GLOBAL_SETS = 0
