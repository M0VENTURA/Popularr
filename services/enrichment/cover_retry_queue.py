"""Durable retry queue for cover-detection lookups hit by MusicBrainz outages.

When MusicBrainz answers 503 (or the shared circuit breaker is open), the
cover pass must stay ACTIVE: it records confirmed hits, marks the pass
``incomplete``, and puts the failed tracks/lookups here instead of clearing
unconfirmed verdicts or writing tags. A low-concurrency worker drains this
table once the breaker closes, with progressive backoff + jitter and no
hammering of MusicBrainz while it is unavailable.
"""

from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Iterable

from sqlalchemy import text

from db.engine import db_session

logger = logging.getLogger(__name__)

TABLE = "cover_retry_queue"

_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    retry_key TEXT PRIMARY KEY,
    track_id TEXT,
    scope_type TEXT NOT NULL DEFAULT 'track',
    scope_key TEXT,
    artist TEXT,
    album TEXT,
    work_mbid TEXT,
    recording_mbid TEXT,
    title TEXT,
    lookup_metadata TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TIMESTAMP,
    last_error TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""

_TABLE_LOCK = threading.Lock()
_TABLE_READY = False
#: Set by the cover pass when it finishes incomplete; cleared once a clean
#: pass / drained queue confirms MusicBrainz lookups are healthy again.
_RESCAN_HOLD = False
_RESCAN_HOLD_REASON = ""


def _ensure_table(*, force: bool = False) -> bool:
    # Execute IF NOT EXISTS on every call rather than trusting an in-process
    # flag: an in-memory SQLite test engine can be recreated/disposed between
    # calls, and a stale True would make every queue write fail.
    with _TABLE_LOCK:
        try:
            with db_session() as session:
                session.execute(text(_DDL))
            return True
        except Exception as exc:
            logger.debug("cover_retry_queue table ensure failed: %s", exc)
            return False


def _now() -> datetime:
    return datetime.now()


def _as_iso(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value or "")


def _retry_key(
    *,
    scope_type: str,
    track_id: str,
    scope_key: str,
    work_mbid: str,
    recording_mbid: str,
) -> str:
    base = str(scope_key or track_id or work_mbid or recording_mbid or "").strip()
    return f"{str(scope_type or 'track').strip()}|{str(track_id or '').strip()}|{base}"[:500]


def retry_delay_seconds(
    attempt_count: int,
    *,
    base_seconds: float | None = None,
    cap_seconds: float | None = None,
) -> float:
    """Progressive exponential backoff with jitter for a queued retry."""
    if base_seconds is None:
        try:
            base_seconds = float(os.environ.get("COVER_RETRY_BASE_SECONDS", "30") or 30)
        except (TypeError, ValueError):
            base_seconds = 30.0
    if cap_seconds is None:
        try:
            cap_seconds = float(os.environ.get("COVER_RETRY_MAX_SECONDS", "3600") or 3600)
        except (TypeError, ValueError):
            cap_seconds = 3600.0
    attempt = max(0, int(attempt_count or 0))
    delay = min(float(base_seconds) * (2 ** min(attempt, 6)), float(cap_seconds))
    return max(1.0, delay + random.uniform(0.0, max(0.5, delay * 0.1)))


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


def hold_rescan_for_cover_incomplete(reason: str = "cover retries pending") -> None:
    global _RESCAN_HOLD, _RESCAN_HOLD_REASON
    _RESCAN_HOLD = True
    _RESCAN_HOLD_REASON = str(reason or "cover retries pending")


def release_rescan_hold() -> None:
    global _RESCAN_HOLD, _RESCAN_HOLD_REASON
    _RESCAN_HOLD = False
    _RESCAN_HOLD_REASON = ""


def is_rescan_held() -> bool:
    return bool(_RESCAN_HOLD)


def rescan_blocked() -> bool:
    """True while cover detection is incomplete or retries are pending."""
    if _RESCAN_HOLD:
        return True
    return backlog_count() > 0


def enqueue_cover_retry(
    *,
    track_id: str | None = None,
    scope_type: str = "track",
    scope_key: str = "",
    artist: str = "",
    album: str = "",
    work_mbid: str = "",
    recording_mbid: str = "",
    title: str = "",
    lookup_metadata: dict[str, Any] | None = None,
    last_error: str = "",
    next_retry_at: datetime | None = None,
    attempt_count: int = 0,
) -> dict[str, Any]:
    """Insert/refresh one failed cover lookup. Never raises to the caller."""
    if not _ensure_table():
        return {"queued": False, "error": "database unavailable"}
    key = _retry_key(
        scope_type=scope_type,
        track_id=str(track_id or ""),
        scope_key=str(scope_key or ""),
        work_mbid=str(work_mbid or ""),
        recording_mbid=str(recording_mbid or ""),
    )
    now = _now()
    due = next_retry_at or now
    metadata_json = ""
    if lookup_metadata is not None:
        try:
            metadata_json = json.dumps(lookup_metadata, default=str, ensure_ascii=False)
        except Exception:
            metadata_json = str(lookup_metadata)
    try:
        with db_session() as session:
            session.execute(
                text(
                    f"""
                    INSERT INTO {TABLE}
                        (retry_key, track_id, scope_type, scope_key, artist, album,
                         work_mbid, recording_mbid, title, lookup_metadata,
                         attempt_count, next_retry_at, last_error, status,
                         created_at, updated_at)
                    VALUES
                        (:retry_key, :track_id, :scope_type, :scope_key, :artist,
                         :album, :work_mbid, :recording_mbid, :title,
                         :lookup_metadata, :attempt_count, :next_retry_at,
                         :last_error, 'pending', :now, :now)
                    ON CONFLICT (retry_key) DO UPDATE SET
                        track_id = COALESCE(EXCLUDED.track_id, track_id),
                        artist = COALESCE(EXCLUDED.artist, artist),
                        album = COALESCE(EXCLUDED.album, album),
                        work_mbid = COALESCE(EXCLUDED.work_mbid, work_mbid),
                        recording_mbid = COALESCE(EXCLUDED.recording_mbid, recording_mbid),
                        title = COALESCE(EXCLUDED.title, title),
                        lookup_metadata = COALESCE(EXCLUDED.lookup_metadata, lookup_metadata),
                        attempt_count = CASE
                            WHEN attempt_count > EXCLUDED.attempt_count
                            THEN attempt_count ELSE EXCLUDED.attempt_count END,
                        next_retry_at = EXCLUDED.next_retry_at,
                        last_error = EXCLUDED.last_error,
                        status = 'pending',
                        updated_at = EXCLUDED.updated_at
                    """
                ),
                {
                    "retry_key": key,
                    "track_id": str(track_id or "") or None,
                    "scope_type": str(scope_type or "track"),
                    "scope_key": str(scope_key or "") or None,
                    "artist": str(artist or "") or None,
                    "album": str(album or "") or None,
                    "work_mbid": str(work_mbid or "") or None,
                    "recording_mbid": str(recording_mbid or "") or None,
                    "title": str(title or "") or None,
                    "lookup_metadata": metadata_json or None,
                    "attempt_count": int(attempt_count or 0),
                    "next_retry_at": due,
                    "last_error": str(last_error or "")[:1000] or None,
                    "now": now,
                },
            )
        return {"queued": True, "retry_key": key}
    except Exception as exc:
        logger.debug("cover_retry_queue enqueue failed: %s", exc)
        return {"queued": False, "error": str(exc)}


def enqueue_cover_retries(items: Iterable[dict[str, Any]]) -> int:
    queued = 0
    for item in items or []:
        if not isinstance(item, dict):
            continue
        result = enqueue_cover_retry(**item)
        if result.get("queued"):
            queued += 1
    return queued


# Common aliases used by callers/tests.
enqueue_retry = enqueue_cover_retry
enqueue = enqueue_cover_retry


def list_pending_retries(limit: int = 50) -> list[dict[str, Any]]:
    """Return pending/retry rows for triage surfaces (newest attempt first)."""
    try:
        if not _ensure_table():
            return []
        with db_session() as session:
            rows = session.execute(
                text(
                    f"SELECT retry_key, track_id, scope_type, scope_key, artist, album, "
                    "work_mbid, recording_mbid, title, attempt_count, next_retry_at, "
                    "last_error, status "
                    f"FROM {TABLE} "
                    "WHERE status IN ('pending', 'retry', 'in_progress') "
                    "ORDER BY COALESCE(next_retry_at, created_at), retry_key "
                    "LIMIT :limit"
                ),
                {"limit": max(1, min(int(limit or 50), 500))},
            ).fetchall() or []
        out: list[dict[str, Any]] = []
        for r in rows:
            mapping = getattr(r, "_mapping", None)
            if mapping is not None:
                out.append(dict(mapping))
            else:
                out.append({
                    "retry_key": r[0], "track_id": r[1], "scope_type": r[2],
                    "scope_key": r[3], "artist": r[4], "album": r[5],
                    "work_mbid": r[6], "recording_mbid": r[7], "title": r[8],
                    "attempt_count": r[9], "next_retry_at": r[10],
                    "last_error": r[11], "status": r[12],
                })
        return out
    except Exception as exc:
        logger.debug("cover_retry_queue list failed: %s", exc)
        return []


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


pending_count = backlog_count


def has_pending_for_album(artist: str, album: str) -> bool:
    if not str(artist or "").strip() or not str(album or "").strip():
        return False
    try:
        if not _ensure_table():
            return False
        with db_session() as session:
            row = session.execute(
                text(
                    f"SELECT 1 FROM {TABLE} "
                    "WHERE status IN ('pending', 'retry', 'in_progress') "
                    "AND LOWER(TRIM(COALESCE(artist, ''))) = LOWER(TRIM(:artist)) "
                    "AND LOWER(TRIM(COALESCE(album, ''))) = LOWER(TRIM(:album)) "
                    "LIMIT 1"
                ),
                {"artist": artist, "album": album},
            ).fetchone()
        return row is not None
    except Exception:
        return False


def _row_key(row: dict[str, Any] | str) -> str:
    if isinstance(row, dict):
        return str(row.get("retry_key") or "")
    return str(row or "")


def mark_done(row: dict[str, Any] | str) -> None:
    key = _row_key(row)
    if not key or not _ensure_table():
        return
    try:
        with db_session() as session:
            session.execute(
                text(f"DELETE FROM {TABLE} WHERE retry_key = :key"),
                {"key": key},
            )
    except Exception as exc:
        logger.debug("cover_retry_queue mark_done failed: %s", exc)


def mark_retry(
    row: dict[str, Any] | str,
    *,
    last_error: str = "",
    attempt_count: int | None = None,
    next_retry_at: datetime | None = None,
    status: str = "retry",
) -> None:
    key = _row_key(row)
    if not key or not _ensure_table():
        return
    current = 0
    if attempt_count is None:
        try:
            with db_session() as session:
                found = session.execute(
                    text(f"SELECT attempt_count FROM {TABLE} WHERE retry_key = :key"),
                    {"key": key},
                ).fetchone()
            current = int(found[0] or 0) if found else 0
        except Exception:
            current = int((row or {}).get("attempt_count") or 0) if isinstance(row, dict) else 0
        attempt = current + 1
    else:
        attempt = int(attempt_count)
    due = next_retry_at or (
        _now() + timedelta(seconds=retry_delay_seconds(attempt))
    )
    try:
        with db_session() as session:
            session.execute(
                text(
                    f"UPDATE {TABLE} SET status = :status, attempt_count = :attempt, "
                    "next_retry_at = :next, last_error = :err, updated_at = :now "
                    "WHERE retry_key = :key"
                ),
                {
                    "key": key,
                    "status": str(status or "retry"),
                    "attempt": attempt,
                    "next": due,
                    "err": str(last_error or "")[:1000] or None,
                    "now": _now(),
                },
            )
    except Exception as exc:
        logger.debug("cover_retry_queue mark_retry failed: %s", exc)


def _due_rows(limit: int, now: datetime, *, ignore_schedule: bool = False) -> list[dict[str, Any]]:
    if not _ensure_table():
        return []
    due_clause = "" if ignore_schedule else "AND (next_retry_at IS NULL OR next_retry_at <= :now) "
    try:
        with db_session() as session:
            rows = session.execute(
                text(
                    f"SELECT retry_key, track_id, scope_type, scope_key, artist, album, "
                    "work_mbid, recording_mbid, title, lookup_metadata, attempt_count, "
                    "next_retry_at, last_error, status "
                    f"FROM {TABLE} "
                    "WHERE status IN ('pending', 'retry') "
                    + due_clause +
                    "ORDER BY COALESCE(next_retry_at, created_at), retry_key "
                    "LIMIT :limit"
                ),
                {"now": now, "limit": max(1, int(limit or 50))},
            ).fetchall() or []
        out: list[dict[str, Any]] = []
        for r in rows:
            m = getattr(r, "_mapping", None)
            if m is not None:
                out.append(dict(m))
            else:
                out.append({
                    "retry_key": r[0], "track_id": r[1], "scope_type": r[2],
                    "scope_key": r[3], "artist": r[4], "album": r[5],
                    "work_mbid": r[6], "recording_mbid": r[7], "title": r[8],
                    "lookup_metadata": r[9], "attempt_count": r[10],
                    "next_retry_at": r[11], "last_error": r[12], "status": r[13],
                })
        return out
    except Exception as exc:
        logger.debug("cover_retry_queue due query failed: %s", exc)
        return []


def _reschedule_for_breaker(rows: list[dict[str, Any]], reset_epoch: float) -> int:
    if not rows:
        return 0
    try:
        reset_dt = datetime.fromtimestamp(reset_epoch)
    except Exception:
        reset_dt = _now() + timedelta(seconds=max(1.0, _breaker_remaining()))
    reset_dt = reset_dt + timedelta(seconds=random.uniform(0.5, 2.0))
    count = 0
    for row in rows:
        key = _row_key(row)
        if not key:
            continue
        try:
            with db_session() as session:
                session.execute(
                    text(
                        f"UPDATE {TABLE} SET status = 'retry', next_retry_at = :next, "
                        "last_error = COALESCE(last_error, :err), updated_at = :now "
                        "WHERE retry_key = :key"
                    ),
                    {
                        "key": key,
                        "next": reset_dt,
                        "err": "MusicBrainz circuit breaker open",
                        "now": _now(),
                    },
                )
            count += 1
        except Exception:
            pass
    return count


def _drain_track_group(
    rows: list[dict[str, Any]],
    *,
    multiple_groups: bool = False,
) -> dict[str, int]:
    """Retry one album's pending tracks via the real cover pass."""
    stats = {"completed": 0, "retry": 0, "failed": 0, "tags_applied": 0, "rescans": 0}
    artist = str(rows[0].get("artist") or "")
    album = str(rows[0].get("album") or "")
    if not artist or not album:
        for row in rows:
            mark_retry(row, last_error="missing album/artist scope")
            stats["retry"] += 1
        return stats

    if _breaker_remaining() > 0:
        return stats

    try:
        from services.enrichment.cover_detection_service import (
            detect_covers_for_album,
            load_tracks_for_album,
        )

        tracks = load_tracks_for_album(artist, album)
    except Exception as exc:
        for row in rows:
            mark_retry(row, last_error=f"track load failed: {exc}")
            stats["retry"] += 1
        return stats

    if not tracks:
        for row in rows:
            mark_retry(row, last_error="album tracks not found")
            stats["retry"] += 1
        return stats

    try:
        results = detect_covers_for_album(
            album=album,
            artist=artist,
            tracks=tracks,
            force=True,
        )
        counts = getattr(results, "pass_counts", None) or {}
    except Exception as exc:
        for row in rows:
            mark_retry(row, last_error=f"cover retry pass failed: {exc}")
            stats["retry"] += 1
        return stats

    incomplete = bool(
        counts.get("incomplete")
        or int(counts.get("dropped_requests") or 0) > 0
    )
    if incomplete:
        err = (
            "MusicBrainz lookups still incomplete: "
            f"{int(counts.get('dropped_requests') or 0)} dropped"
        )
        for row in rows:
            mark_retry(row, last_error=err)
            stats["retry"] += 1
        return stats

    # Clean pass: only now clear the queued rows and let the normal clean-pass
    # tag writes stand. The caller requests ONE rescan once the whole batch is
    # clean and no pending rows remain.
    for row in rows:
        mark_done(row)
        stats["completed"] += 1
    try:
        # File tags are written by the detector on a clean pass; count the
        # affected tracks for reporting only.
        stats["tags_applied"] = len([r for r in (results or []) if isinstance(r, dict)])
    except Exception:
        pass
    return stats


def _drain_lookup_row(row: dict[str, Any]) -> bool:
    """Retry a work/lookup-scoped row. Returns True when resolved cleanly."""
    scope_type = str(row.get("scope_type") or "lookup")
    if scope_type == "work" and str(row.get("work_mbid") or row.get("scope_key") or "").strip():
        work_id = str(row.get("work_mbid") or row.get("scope_key") or "").strip()
        try:
            from services.enrichment.cover_detector_impl import CoverDetector

            det = CoverDetector(db_connection=None)
            det._work_writers(work_id)
            det._work_recordings(work_id)
            if _breaker_remaining() > 0:
                return False
            return True
        except Exception:
            return False
    return True


def drain_cover_retry_queue(
    limit: int = 50,
    *,
    workers: int = 1,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Process due retries; low concurrency and breaker-aware.

    Never raises for provider/queue failures. Progress is persisted per row so
    a crash resumes with the same progressive backoff.
    """
    stats: dict[str, Any] = {
        "processed": 0,
        "completed": 0,
        "retry": 0,
        "failed": 0,
        "tags_applied": 0,
        "rescans": 0,
        "deferred": False,
        "backlog": 0,
        "breaker_reset_at": None,
    }
    if not _ensure_table():
        return stats
    now = now or _now()
    rows = _due_rows(max(1, int(limit or 50)), now, ignore_schedule=bool(force))
    remaining = _breaker_remaining()
    if remaining > 0 and not force:
        reset_epoch = _breaker_reset_epoch() or (time.time() + remaining)
        deferred = _reschedule_for_breaker(rows, reset_epoch)
        stats["deferred"] = True
        stats["retry"] = deferred
        stats["backlog"] = backlog_count()
        stats["breaker_reset_at"] = _as_iso(datetime.fromtimestamp(reset_epoch)) if reset_epoch else None
        return stats

    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    lookup_rows: list[dict[str, Any]] = []
    for row in rows:
        if str(row.get("scope_type") or "track") == "track" and str(row.get("artist") or "").strip() and str(row.get("album") or "").strip():
            groups.setdefault(
                (str(row["artist"]).strip().casefold(), str(row["album"]).strip().casefold()),
                [],
            ).append(row)
        else:
            lookup_rows.append(row)

    for _key, group in groups.items():
        if _breaker_remaining() > 0 and not force:
            reset_epoch = _breaker_reset_epoch() or (time.time() + _breaker_remaining())
            stats["retry"] += _reschedule_for_breaker(group, reset_epoch)
            stats["deferred"] = True
            stats["breaker_reset_at"] = _as_iso(datetime.fromtimestamp(reset_epoch))
            continue
        stats["processed"] += len(group)
        outcome = _drain_track_group(group, multiple_groups=len(groups) > 1)
        for k in ("completed", "retry", "failed", "tags_applied"):
            stats[k] += int(outcome.get(k) or 0)

    for row in lookup_rows:
        stats["processed"] += 1
        if _breaker_remaining() > 0 and not force:
            mark_retry(row, last_error="MusicBrainz circuit breaker open")
            stats["retry"] += 1
            stats["deferred"] = True
            continue
        if _drain_lookup_row(row):
            mark_done(row)
            stats["completed"] += 1
        else:
            mark_retry(row, last_error="MusicBrainz lookup still unavailable")
            stats["retry"] += 1

    stats["backlog"] = backlog_count()
    # Clear the in-process hold and request ONE rescan only when the queue is
    # completely clean. This is the single point where tags/rescans resume.
    if stats["completed"] > 0 and stats["backlog"] == 0 and _breaker_remaining() <= 0:
        release_rescan_hold()
        try:
            from services.scanning.navidrome_rescan_service import (
                consume_rescan_required,
                request_rescan,
            )

            try:
                consume_rescan_required()
            except Exception:
                pass
            request_rescan("cover retry clean pass")
            stats["rescans"] += 1
        except Exception as exc:
            logger.debug("cover retry rescan request failed: %s", exc)
    return stats


# Common aliases.
drain = drain_cover_retry_queue
drain_cover_retries = drain_cover_retry_queue


def reset_retry_state() -> None:
    """Reset in-process hold flags (tests / process recovery)."""
    release_rescan_hold()
