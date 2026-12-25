"""Durable retry queue for background MusicBrainz tasks.

A circuit breaker may only DELAY work. Operations that could not complete
because the provider was unavailable record a job here; a low-concurrency
drainer retries it after the breaker closes and never loses the task across a
process restart or cancellation. Executors are registered by job type so new
background operations can join the queue without changing its storage.
"""

from __future__ import annotations

import json
import logging
import os
import random
import threading
from datetime import datetime, timedelta
from typing import Any, Callable

from sqlalchemy import text

from db.engine import db_session

logger = logging.getLogger(__name__)

TABLE = "musicbrainz_retry_queue"

_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    retry_key TEXT PRIMARY KEY,
    job_type TEXT NOT NULL,
    payload TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 3,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TIMESTAMP,
    last_error TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""

_TABLE_LOCK = threading.Lock()
_JOB_HANDLERS: dict[str, Callable[[dict[str, Any]], Any]] = {}


def _ensure_table() -> bool:
    with _TABLE_LOCK:
        try:
            with db_session() as session:
                session.execute(text(_DDL))
            return True
        except Exception as exc:
            logger.debug("musicbrainz_retry_queue table ensure failed: %s", exc)
            return False


def _now() -> datetime:
    return datetime.now()


def _breaker_remaining() -> float:
    try:
        from api_clients.musicbrainz_http import circuit_remaining_seconds

        return max(0.0, float(circuit_remaining_seconds() or 0.0))
    except Exception:
        return 0.0


def _breaker_reset_epoch() -> float:
    try:
        from api_clients.musicbrainz_http import circuit_reset_at

        return float(circuit_reset_at() or 0.0)
    except Exception:
        return 0.0


def retry_delay_seconds(attempt_count: int) -> float:
    try:
        base = float(os.environ.get("MUSICBRAINZ_RETRY_BASE_SECONDS", "60") or 60)
    except (TypeError, ValueError):
        base = 60.0
    try:
        cap = float(os.environ.get("MUSICBRAINZ_RETRY_MAX_SECONDS", "3600") or 3600)
    except (TypeError, ValueError):
        cap = 3600.0
    attempt = max(0, int(attempt_count or 0))
    delay = min(float(base) * (2 ** min(attempt, 6)), float(cap))
    return max(1.0, delay + random.uniform(0.0, max(0.5, delay * 0.1)))


def _default_key(job_type: str, payload: dict[str, Any]) -> str:
    try:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    except Exception:
        encoded = str(payload)
    return f"{job_type}|{encoded}"[:500]


def register_musicbrainz_retry_job(
    job_type: str, handler: Callable[[dict[str, Any]], Any]
) -> None:
    _JOB_HANDLERS[str(job_type or "").strip()] = handler


def enqueue_musicbrainz_retry(
    job_type: str,
    payload: dict[str, Any],
    *,
    retry_key: str | None = None,
    priority: int = 3,
    last_error: str = "",
    next_retry_at: datetime | None = None,
    attempt_count: int = 0,
) -> dict[str, Any]:
    job_type = str(job_type or "").strip()
    if not job_type or not isinstance(payload, dict):
        return {"queued": False, "error": "invalid job"}
    if not _ensure_table():
        return {"queued": False, "error": "database unavailable"}
    key = str(retry_key or "").strip() or _default_key(job_type, payload)
    now = _now()
    due = next_retry_at or now
    try:
        encoded = json.dumps(payload, default=str, ensure_ascii=False)
    except Exception:
        encoded = str(payload)
    try:
        with db_session() as session:
            session.execute(
                text(
                    f"""
                    INSERT INTO {TABLE}
                        (retry_key, job_type, payload, priority, attempt_count,
                         next_retry_at, last_error, status, created_at, updated_at)
                    VALUES
                        (:retry_key, :job_type, :payload, :priority, :attempt_count,
                         :next_retry_at, :last_error, 'pending', :now, :now)
                    ON CONFLICT (retry_key) DO UPDATE SET
                        job_type = EXCLUDED.job_type,
                        payload = EXCLUDED.payload,
                        priority = EXCLUDED.priority,
                        next_retry_at = CASE
                            WHEN next_retry_at IS NULL OR EXCLUDED.next_retry_at < next_retry_at
                            THEN EXCLUDED.next_retry_at ELSE next_retry_at END,
                        last_error = COALESCE(EXCLUDED.last_error, last_error),
                        status = 'pending',
                        updated_at = EXCLUDED.updated_at
                    """
                ),
                {
                    "retry_key": key,
                    "job_type": job_type,
                    "payload": encoded,
                    "priority": max(1, int(priority or 3)),
                    "attempt_count": max(0, int(attempt_count or 0)),
                    "next_retry_at": due,
                    "last_error": str(last_error or "")[:1000] or None,
                    "now": now,
                },
            )
        return {"queued": True, "retry_key": key}
    except Exception as exc:
        logger.debug("musicbrainz_retry_queue enqueue failed: %s", exc)
        return {"queued": False, "error": str(exc)}


def backlog_count() -> int:
    try:
        if not _ensure_table():
            return 0
        with db_session() as session:
            row = session.execute(
                text(
                    f"SELECT COUNT(*) FROM {TABLE} "
                    "WHERE status IN ('pending', 'retry', 'in_progress')"
                )
            ).fetchone()
        return int(row[0] if row else 0)
    except Exception:
        return 0


def list_pending_retries(limit: int = 50) -> list[dict[str, Any]]:
    try:
        if not _ensure_table():
            return []
        with db_session() as session:
            rows = session.execute(
                text(
                    f"SELECT retry_key, job_type, payload, priority, attempt_count, "
                    "next_retry_at, last_error, status "
                    f"FROM {TABLE} WHERE status IN ('pending', 'retry', 'in_progress') "
                    "ORDER BY priority, COALESCE(next_retry_at, created_at), retry_key "
                    "LIMIT :limit"
                ),
                {"limit": max(1, min(int(limit or 50), 500))},
            ).fetchall() or []
        out: list[dict[str, Any]] = []
        for row in rows:
            mapping = getattr(row, "_mapping", None)
            data = dict(mapping) if mapping is not None else {
                "retry_key": row[0],
                "job_type": row[1],
                "payload": row[2],
                "priority": row[3],
                "attempt_count": row[4],
                "next_retry_at": row[5],
                "last_error": row[6],
                "status": row[7],
            }
            try:
                data["payload"] = json.loads(data.get("payload") or "{}")
            except Exception:
                data["payload"] = {}
            out.append(data)
        return out
    except Exception as exc:
        logger.debug("musicbrainz_retry_queue list failed: %s", exc)
        return []


def _due_rows(limit: int, now: datetime) -> list[dict[str, Any]]:
    if not _ensure_table():
        return []
    try:
        with db_session() as session:
            rows = session.execute(
                text(
                    f"SELECT retry_key, job_type, payload, priority, attempt_count, "
                    "next_retry_at, last_error, status "
                    f"FROM {TABLE} WHERE status IN ('pending', 'retry') "
                    "AND (next_retry_at IS NULL OR next_retry_at <= :now) "
                    "ORDER BY priority, COALESCE(next_retry_at, created_at), retry_key "
                    "LIMIT :limit"
                ),
                {"now": now, "limit": max(1, int(limit or 25))},
            ).fetchall() or []
        out: list[dict[str, Any]] = []
        for row in rows:
            mapping = getattr(row, "_mapping", None)
            data = dict(mapping) if mapping is not None else {
                "retry_key": row[0],
                "job_type": row[1],
                "payload": row[2],
                "priority": row[3],
                "attempt_count": row[4],
                "next_retry_at": row[5],
                "last_error": row[6],
                "status": row[7],
            }
            try:
                data["payload"] = json.loads(data.get("payload") or "{}")
            except Exception:
                data["payload"] = {}
            out.append(data)
        return out
    except Exception as exc:
        logger.debug("musicbrainz_retry_queue due query failed: %s", exc)
        return []


def _claim(row: dict[str, Any]) -> bool:
    key = str(row.get("retry_key") or "")
    if not key:
        return False
    try:
        with db_session() as session:
            result = session.execute(
                text(
                    f"UPDATE {TABLE} SET status = 'in_progress', updated_at = :now "
                    "WHERE retry_key = :key AND status IN ('pending', 'retry')"
                ),
                {"key": key, "now": _now()},
            )
            return bool(result.rowcount)
    except Exception:
        return False


def _mark_done(row: dict[str, Any]) -> None:
    key = str(row.get("retry_key") or "")
    if not key:
        return
    try:
        with db_session() as session:
            session.execute(
                text(f"DELETE FROM {TABLE} WHERE retry_key = :key"),
                {"key": key},
            )
    except Exception as exc:
        logger.debug("musicbrainz_retry_queue mark_done failed: %s", exc)


def _mark_retry(row: dict[str, Any], error: str) -> None:
    key = str(row.get("retry_key") or "")
    if not key:
        return
    attempt = int(row.get("attempt_count") or 0) + 1
    reset_epoch = _breaker_reset_epoch()
    if reset_epoch > 0:
        due_epoch = reset_epoch + random.uniform(0.5, 2.0)
        due = datetime.fromtimestamp(due_epoch)
    else:
        due = _now() + timedelta(seconds=retry_delay_seconds(attempt))
    try:
        with db_session() as session:
            session.execute(
                text(
                    f"UPDATE {TABLE} SET status = 'retry', attempt_count = :attempt, "
                    "next_retry_at = :next, last_error = :err, updated_at = :now "
                    "WHERE retry_key = :key"
                ),
                {
                    "key": key,
                    "attempt": attempt,
                    "next": due,
                    "err": str(error or "")[:1000] or None,
                    "now": _now(),
                },
            )
    except Exception as exc:
        logger.debug("musicbrainz_retry_queue mark_retry failed: %s", exc)


def _execute_album_missing_tracks(payload: dict[str, Any]) -> dict[str, Any]:
    from services.metadata.album_missing_service import get_missing_tracks

    artist = str(payload.get("artist") or "").strip()
    album = str(payload.get("album") or "").strip()
    if not artist or not album:
        return {"missing_count": 0, "provider_error": False}
    result = get_missing_tracks(
        artist,
        album,
        release_mbid=str(payload.get("release_mbid") or "").strip() or None,
        enqueue_retry=False,
    )
    if isinstance(result, dict) and result.get("provider_error"):
        raise RuntimeError(str(result.get("provider_error")))
    return {"missing_count": int((result or {}).get("missing_count") or 0)}


register_musicbrainz_retry_job("album_missing_tracks", _execute_album_missing_tracks)


def _execute_scan_album(payload: dict[str, Any]) -> dict[str, Any]:
    """Retry one album parked by the scan while the MusicBrainz breaker was open."""
    from services.popularity.pipeline import run_popularity_scan

    artist = str(payload.get("artist") or "").strip()
    album = str(payload.get("album") or "").strip()
    if not artist or not album:
        return {"skipped": True, "reason": "missing artist or album"}
    result = run_popularity_scan(
        artist_filter=artist,
        album_filter=album,
        track_id_filter=str(payload.get("track_id_filter") or "").strip() or None,
        force=bool(payload.get("force")),
        metadata_only=bool(payload.get("metadata_only")),
        popularity_only=bool(payload.get("popularity_only")),
        singles_only=bool(payload.get("singles_only")),
        caller_scan_type="retry",
    )
    if result is False:
        return {"stopped": True}
    if isinstance(result, dict) and int(result.get("parked_albums") or 0) > 0:
        raise RuntimeError("MusicBrainz still unavailable — album re-parked")
    return result if isinstance(result, dict) else {"result": result}


register_musicbrainz_retry_job("scan_album", _execute_scan_album)


def drain_musicbrainz_retry_queue(limit: int = 25) -> dict[str, Any]:
    """Retry due MusicBrainz jobs, delaying all work while the breaker is open."""
    if not _ensure_table():
        return {"processed": 0, "completed": 0, "retry": 0, "deferred": True, "backlog": 0}
    if _breaker_remaining() > 0:
        return {
            "processed": 0,
            "completed": 0,
            "retry": 0,
            "deferred": True,
            "backlog": backlog_count(),
        }
    rows = _due_rows(limit, _now())
    stats = {"processed": 0, "completed": 0, "retry": 0, "deferred": False}
    for row in rows:
        if _breaker_remaining() > 0:
            stats["deferred"] = True
            break
        if not _claim(row):
            continue
        stats["processed"] += 1
        handler = _JOB_HANDLERS.get(str(row.get("job_type") or ""))
        if handler is None:
            _mark_retry(row, f"unknown job type: {row.get('job_type')}")
            stats["retry"] += 1
            continue
        try:
            handler(dict(row.get("payload") or {}))
            _mark_done(row)
            stats["completed"] += 1
        except Exception as exc:
            _mark_retry(row, str(exc))
            stats["retry"] += 1
    stats["backlog"] = backlog_count()
    return stats
