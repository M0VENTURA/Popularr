"""Repository helpers for the cross-process MusicBrainz request queue."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text

from db.engine import db_session

#: Allowance for small clock differences between app processes when deciding
#: whether an in-flight row is legitimately live. Anything further in the
#: future is a legacy/bad timestamp and must not block the global slot.
_FUTURE_SKEW = timedelta(seconds=60)
_PENDING_TTL = timedelta(hours=2)


def _pending_ttl() -> timedelta:
    try:
        max_wait = float(
            os.getenv("MUSICBRAINZ_REQUEST_QUEUE_MAX_WAIT_SECONDS", "3600") or 3600
        )
    except (TypeError, ValueError):
        max_wait = 3600.0
    return max(_PENDING_TTL, timedelta(seconds=max_wait + 600.0))


def _utcnow() -> datetime:
    """Naive UTC timestamp matching the column type (TIMESTAMP without TZ)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def table_available() -> bool:
    try:
        from sqlalchemy import inspect

        from db.engine import get_engine

        return bool(inspect(get_engine()).has_table("musicbrainz_request_queue"))
    except Exception:
        return False


def enqueue(
    request_id: str,
    *,
    priority: int,
    endpoint: str,
    params: str,
    timeout: float | None,
) -> bool:
    now = _utcnow()
    try:
        with db_session() as session:
            session.execute(
                text(
                    "INSERT INTO musicbrainz_request_queue "
                    "(request_id, priority, endpoint, params, timeout, status, created_at) "
                    "VALUES (:request_id, :priority, :endpoint, :params, :timeout, 'pending', :created_at)"
                ),
                {
                    "request_id": request_id,
                    "priority": int(priority),
                    "endpoint": endpoint,
                    "params": params,
                    "timeout": timeout,
                    "created_at": now,
                },
            )
            session.commit()
        return True
    except Exception:
        return False


def peek_next_pending() -> dict[str, Any] | None:
    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT request_id, priority, endpoint, params, timeout, status "
                    "FROM musicbrainz_request_queue "
                    "WHERE status = 'pending' "
                    "ORDER BY priority ASC, created_at ASC, request_id ASC "
                    "LIMIT 1"
                )
            ).mappings().first()
        return dict(row) if row else None
    except Exception:
        return None


def running_request(*, lease_seconds: float = 600.0) -> dict[str, Any] | None:
    """Return the live claimed request, if any.

    Used so (a) a foreground WebUI call can bypass a slow background row, and
    (b) a caller waiting in the queue can log WHICH request currently holds
    the global execution slot. Stale or future-dated legacy timestamps are
    ignored so a crashed worker cannot block the queue.
    """
    now = _utcnow()
    stale_before = now - timedelta(seconds=float(lease_seconds or 600.0))
    future_limit = now + _FUTURE_SKEW
    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT request_id, priority, endpoint, started_at "
                    "FROM musicbrainz_request_queue "
                    "WHERE status = 'running' "
                    "  AND started_at IS NOT NULL "
                    "  AND started_at >= :stale_before "
                    "  AND started_at <= :future_limit "
                    "ORDER BY started_at ASC LIMIT 1"
                ),
                {"stale_before": stale_before, "future_limit": future_limit},
            ).mappings().first()
        return dict(row) if row else None
    except Exception:
        return None


def running_request_exists(*, lease_seconds: float = 600.0) -> bool:
    """True while another process/worker has a live claimed request."""
    return running_request(lease_seconds=lease_seconds) is not None


def claim_request(request_id: str, *, lease_seconds: float = 600.0) -> bool:
    now = _utcnow()
    stale_before = now - timedelta(seconds=float(lease_seconds or 600.0))
    future_limit = now + _FUTURE_SKEW
    try:
        with db_session() as session:
            result = session.execute(
                text(
                    "UPDATE musicbrainz_request_queue "
                    "SET status = 'running', started_at = :now "
                    "WHERE request_id = :request_id AND status = 'pending' "
                    "  AND NOT EXISTS ("
                    "      SELECT 1 FROM musicbrainz_request_queue running "
                    "      WHERE running.status = 'running' "
                    "        AND running.started_at IS NOT NULL "
                    "        AND running.started_at >= :stale_before "
                    "        AND running.started_at <= :future_limit"
                    "  )"
                ),
                {
                    "request_id": request_id,
                    "now": now,
                    "stale_before": stale_before,
                    "future_limit": future_limit,
                },
            )
            session.commit()
            return int(result.rowcount or 0) > 0
    except Exception:
        return False


def complete_request(
    request_id: str,
    result: str | None,
    *,
    error: str | None = None,
) -> bool:
    try:
        with db_session() as session:
            result_obj = session.execute(
                text(
                    "UPDATE musicbrainz_request_queue "
                    "SET status = :status, result = :result, error = :error, "
                    "    completed_at = :completed_at "
                    "WHERE request_id = :request_id AND status = 'running'"
                ),
                {
                    "request_id": request_id,
                    "status": "failed" if error else "done",
                    "result": result,
                    "error": error,
                    "completed_at": _utcnow(),
                },
            )
            session.commit()
            return int(result_obj.rowcount or 0) > 0
    except Exception:
        return False


def get_request(request_id: str) -> dict[str, Any] | None:
    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT request_id, priority, endpoint, params, timeout, status, "
                    "       result, error, created_at, started_at, completed_at "
                    "FROM musicbrainz_request_queue WHERE request_id = :request_id"
                ),
                {"request_id": request_id},
            ).mappings().first()
        return dict(row) if row else None
    except Exception:
        return None


def cancel_request(request_id: str) -> None:
    try:
        with db_session() as session:
            session.execute(
                text(
                    "UPDATE musicbrainz_request_queue "
                    "SET status = 'cancelled', completed_at = :completed_at "
                    "WHERE request_id = :request_id AND status IN ('pending', 'running')"
                ),
                {"request_id": request_id, "completed_at": _utcnow()},
            )
            session.commit()
    except Exception:
        pass


def cleanup_old_rows(cutoff: str) -> int:
    now = _utcnow()
    stale_cutoff = now - timedelta(minutes=30)
    future_limit = now + _FUTURE_SKEW
    pending_cutoff = now - _pending_ttl()
    try:
        with db_session() as session:
            result = session.execute(
                text(
                    "DELETE FROM musicbrainz_request_queue "
                    "WHERE (status IN ('done', 'failed', 'cancelled') "
                    "       AND completed_at IS NOT NULL "
                    "       AND (completed_at < :cutoff "
                    "            OR completed_at > :future_limit)) "
                    "   OR (status = 'running' "
                    "       AND started_at IS NOT NULL "
                    "       AND (started_at < :stale_cutoff "
                    "            OR started_at > :future_limit)) "
                    "   OR (status = 'pending' "
                    "       AND created_at IS NOT NULL "
                    "       AND (created_at < :pending_cutoff "
                    "            OR created_at > :future_limit))"
                ),
                {
                    "cutoff": cutoff,
                    "stale_cutoff": stale_cutoff,
                    "future_limit": future_limit,
                    "pending_cutoff": pending_cutoff,
                },
            )
            session.commit()
            return int(result.rowcount or 0)
    except Exception:
        return 0
