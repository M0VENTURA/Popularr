"""Repository helpers for the cross-process MusicBrainz request queue."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text

from db.engine import db_session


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
    try:
        with db_session() as session:
            session.execute(
                text(
                    "INSERT INTO musicbrainz_request_queue "
                    "(request_id, priority, endpoint, params, timeout, status) "
                    "VALUES (:request_id, :priority, :endpoint, :params, :timeout, 'pending')"
                ),
                {
                    "request_id": request_id,
                    "priority": int(priority),
                    "endpoint": endpoint,
                    "params": params,
                    "timeout": timeout,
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


def running_request_exists(*, lease_seconds: float = 600.0) -> bool:
    """True while another process/worker has a live claimed request.

    Used so a foreground (WebUI) call does not sit behind the single queued
    execution slot for a slow background request (a release fetch waiting on a
    timeout/breaker can hold it for 60s+).
    """
    stale_before = (
        datetime.utcnow() - timedelta(seconds=float(lease_seconds or 600.0))
    ).strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT 1 FROM musicbrainz_request_queue "
                    "WHERE status = 'running' "
                    "  AND started_at IS NOT NULL "
                    "  AND started_at >= :stale_before "
                    "LIMIT 1"
                ),
                {"stale_before": stale_before},
            ).first()
        return row is not None
    except Exception:
        return False


def claim_request(request_id: str, *, lease_seconds: float = 600.0) -> bool:
    stale_before = (
        datetime.utcnow() - timedelta(seconds=float(lease_seconds or 600.0))
    ).strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_session() as session:
            result = session.execute(
                text(
                    "UPDATE musicbrainz_request_queue "
                    "SET status = 'running', started_at = CURRENT_TIMESTAMP "
                    "WHERE request_id = :request_id AND status = 'pending' "
                    "  AND NOT EXISTS ("
                    "      SELECT 1 FROM musicbrainz_request_queue running "
                    "      WHERE running.status = 'running' "
                    "        AND running.started_at IS NOT NULL "
                    "        AND running.started_at >= :stale_before"
                    "  )"
                ),
                {"request_id": request_id, "stale_before": stale_before},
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
                    "    completed_at = CURRENT_TIMESTAMP "
                    "WHERE request_id = :request_id AND status = 'running'"
                ),
                {
                    "request_id": request_id,
                    "status": "failed" if error else "done",
                    "result": result,
                    "error": error,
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
                    "SET status = 'cancelled', completed_at = CURRENT_TIMESTAMP "
                    "WHERE request_id = :request_id AND status IN ('pending', 'running')"
                ),
                {"request_id": request_id},
            )
            session.commit()
    except Exception:
        pass


def cleanup_old_rows(cutoff: str) -> int:
    try:
        with db_session() as session:
            result = session.execute(
                text(
                    "DELETE FROM musicbrainz_request_queue "
                    "WHERE (status IN ('done', 'failed', 'cancelled') "
                    "       AND completed_at IS NOT NULL "
                    "       AND completed_at < :cutoff) "
                    "   OR (status = 'running' "
                    "       AND started_at IS NOT NULL "
                    "       AND started_at < :stale_cutoff)"
                ),
                {
                    "cutoff": cutoff,
                    "stale_cutoff": (
                        datetime.utcnow() - timedelta(minutes=30)
                    ).strftime("%Y-%m-%d %H:%M:%S"),
                },
            )
            session.commit()
            return int(result.rowcount or 0)
    except Exception:
        return 0
