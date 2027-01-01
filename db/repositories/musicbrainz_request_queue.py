"""Repository helpers for the cross-process MusicBrainz request queue."""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from db.engine import db_session

logger = logging.getLogger(__name__)

#: The dispatcher thread runs in the same process as HTTP requests and scans,
#: whose DB pool can be saturated under load. A small DEDICATED pool keeps
#: claim/complete state transitions from queueing behind unrelated work.
#:
#: ⚠️ IT IS NOT ONE CONNECTION. ``_queue_dispatcher_session`` is also used by
#: every waiter's 1 s poll (``try_get_request``) and the per-request watcher
#: thread, so with ``pool_size=1`` those polls starved claim/complete — the
#: reported 1,893 "MusicBrainz queue claim/completion was slow" warnings (the
#: 2 s threshold tripped on effectively every request). A few connections let
#: the dispatcher's own transition jump the short waiter reads.
_DISPATCH_ENGINE_LOCK = threading.Lock()
_DISPATCH_ENGINE: Any = None
_DISPATCH_FACTORY: sessionmaker[Session] | None = None
_DISPATCH_DISABLED = False


def _dispatcher_session_factory() -> sessionmaker[Session] | None:
    global _DISPATCH_ENGINE, _DISPATCH_FACTORY, _DISPATCH_DISABLED
    if _DISPATCH_DISABLED:
        return None
    if _DISPATCH_FACTORY is not None:
        return _DISPATCH_FACTORY
    with _DISPATCH_ENGINE_LOCK:
        if _DISPATCH_DISABLED:
            return None
        if _DISPATCH_FACTORY is not None:
            return _DISPATCH_FACTORY
        try:
            from db import engine as db_engine

            main_engine = db_engine.get_engine()
            if main_engine.dialect.name != "postgresql":
                _DISPATCH_DISABLED = True
                return None
            url = db_engine.db_settings.sync_url
            _DISPATCH_ENGINE = create_engine(
                url,
                pool_size=3,
                max_overflow=0,
                pool_timeout=10,
                pool_recycle=db_engine.db_settings.db_pool_recycle_seconds,
                connect_args=db_engine._build_connect_args(url),
            )
            _DISPATCH_FACTORY = sessionmaker(
                bind=_DISPATCH_ENGINE, expire_on_commit=False
            )
            return _DISPATCH_FACTORY
        except Exception as exc:
            logger.debug(
                "MusicBrainz queue dedicated dispatcher pool unavailable",
                extra={"error": str(exc)},
            )
            _DISPATCH_DISABLED = True
            return None


@contextmanager
def _queue_dispatcher_session() -> Iterator[Session]:
    factory = _dispatcher_session_factory()
    if factory is None:
        with db_session() as session:
            yield session
        return
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

#: Allowance for small clock differences between app processes when deciding
#: whether an in-flight row is legitimately live. Anything further in the
#: future is a legacy/bad timestamp and must not block the global slot.
_FUTURE_SKEW = timedelta(seconds=60)
_PENDING_TTL = timedelta(hours=2)
#: A claimed request is executing, not waiting; the slowest legitimate
#: MusicBrainz call is ~2 x 30s timeouts plus retry waits. Two minutes is
#: comfortably above that and recovers a dead/stuck worker ten times faster
#: than the old 10-minute lease (which blocked the entire global queue).
_DEFAULT_RUNNING_LEASE_SECONDS = 120.0


def running_lease_seconds() -> float:
    try:
        value = float(
            os.getenv(
                "MUSICBRAINZ_REQUEST_QUEUE_LEASE_SECONDS",
                str(_DEFAULT_RUNNING_LEASE_SECONDS),
            )
            or _DEFAULT_RUNNING_LEASE_SECONDS
        )
    except (TypeError, ValueError):
        value = _DEFAULT_RUNNING_LEASE_SECONDS
    return max(30.0, min(value, 3600.0))


def _parse_utc_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        text_value = value.strip().replace("Z", "")
        for fmt in (
            "%Y-%m-%d %H:%M:%S.%f",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f",
            "%Y-%m-%dT%H:%M:%S",
        ):
            try:
                return datetime.strptime(text_value, fmt)
            except ValueError:
                continue
    return None


def running_row_is_stale(
    row: dict[str, Any] | None,
    *,
    lease_seconds: float | None = None,
) -> bool:
    """True when a ``running`` row's claim has outlived the execution lease."""
    if not isinstance(row, dict):
        return True
    if str(row.get("status") or "").lower() != "running":
        return False
    started = _parse_utc_timestamp(row.get("started_at"))
    if started is None:
        return True
    now = _utcnow()
    lease = running_lease_seconds() if lease_seconds is None else float(lease_seconds)
    return started < now - timedelta(seconds=lease) or started > now + _FUTURE_SKEW


#: How long a queued lookup may wait for the single global MusicBrainz slot
#: before it gives up as a dropped request (`queue_timeout`).
#:
#: ⚠️ THIS USED TO BE ONE HOUR (3600 s). Reported in a full-scan log: the scan's
#: album enrich phase has a 120 s budget, yet a single queued lookup could
#: block a track worker for up to an hour — so an album phase was abandoned at
#: its budget, retried straight away, and ran into the same wait again (four
#: consecutive 120 s attempts for the same album). Three minutes is long enough
#: for a congested queue (waits of 20-40 s are routine) and short enough that a
#: lookup that cannot be served fails fast: the scan marks the track as a
#: dropped request and retries only those, and the album can move on.
DEFAULT_QUEUE_MAX_WAIT_SECONDS = 180.0


def queue_max_wait_seconds() -> float:
    """The queue wait cap in seconds (``MUSICBRAINZ_REQUEST_QUEUE_MAX_WAIT_SECONDS``)."""
    raw = str(os.getenv("MUSICBRAINZ_REQUEST_QUEUE_MAX_WAIT_SECONDS", "") or "").strip()
    if not raw:
        return DEFAULT_QUEUE_MAX_WAIT_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_QUEUE_MAX_WAIT_SECONDS
    return value if value >= 0 else DEFAULT_QUEUE_MAX_WAIT_SECONDS


def _pending_ttl() -> timedelta:
    return max(_PENDING_TTL, timedelta(seconds=queue_max_wait_seconds() + 600.0))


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


def find_inflight_duplicate(
    endpoint: str,
    params: str,
    *,
    exclude_request_id: str | None = None,
    lease_seconds: float | None = None,
) -> dict[str, Any] | None:
    """Find a live pending/running row for the same endpoint and params.

    Used to coalesce identical concurrent callers onto one queue execution
    instead of filling the single global MusicBrainz slot with duplicate rows.
    Stale/future-dated ``running`` rows are ignored so a crashed worker cannot
    capture every new caller.
    """
    now = _utcnow()
    pending_cutoff = now - _pending_ttl()
    lease = running_lease_seconds() if lease_seconds is None else float(lease_seconds)
    stale_before = now - timedelta(seconds=lease)
    future_limit = now + _FUTURE_SKEW
    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT request_id, priority, status, timeout "
                    "FROM musicbrainz_request_queue "
                    "WHERE endpoint = :endpoint "
                    "  AND COALESCE(params, '') = COALESCE(:params, '') "
                    "  AND ("
                    "      (status = 'pending' "
                    "       AND created_at IS NOT NULL "
                    "       AND created_at >= :pending_cutoff "
                    "       AND created_at <= :future_limit) "
                    "   OR (status = 'running' "
                    "       AND started_at IS NOT NULL "
                    "       AND started_at >= :stale_before "
                    "       AND started_at <= :future_limit)"
                    "  ) "
                    "  AND (:exclude = '' OR request_id <> :exclude) "
                    "ORDER BY CASE WHEN status = 'running' THEN 0 ELSE 1 END, "
                    "         priority ASC, created_at ASC, request_id ASC "
                    "LIMIT 1"
                ),
                {
                    "endpoint": endpoint,
                    "params": params,
                    "exclude": exclude_request_id or "",
                    "pending_cutoff": pending_cutoff,
                    "stale_before": stale_before,
                    "future_limit": future_limit,
                },
            ).mappings().first()
        return dict(row) if row else None
    except Exception:
        return None


def promote_request_priority(request_id: str, priority: int) -> bool:
    """Raise a pending row's priority if the joining caller is more urgent."""
    try:
        with db_session() as session:
            result = session.execute(
                text(
                    "UPDATE musicbrainz_request_queue "
                    "SET priority = :priority "
                    "WHERE request_id = :request_id "
                    "  AND status IN ('pending', 'running') "
                    "  AND priority > :priority"
                ),
                {"request_id": request_id, "priority": int(priority)},
            )
            session.commit()
            return int(result.rowcount or 0) > 0
    except Exception:
        return False


def requeue_request(request_id: str) -> bool:
    """Return a claimed-but-not-executed row to pending without losing it."""
    try:
        with _queue_dispatcher_session() as session:
            result = session.execute(
                text(
                    "UPDATE musicbrainz_request_queue "
                    "SET status = 'pending', started_at = NULL, completed_at = NULL, "
                    "    result = NULL, error = NULL "
                    "WHERE request_id = :request_id AND status = 'running'"
                ),
                {"request_id": request_id},
            )
            session.commit()
            return int(result.rowcount or 0) > 0
    except Exception:
        return False


#: How long a pending row may wait before it is served ahead of newer,
#: higher-priority rows.
#:
#: ⚠️ ANTI-STARVATION. The queue was STRICT priority (``priority ASC`` first),
#: so a steady trickle of WebUI (1) and download-queue (2) lookups starved the
#: scan's background (3) rows: reported in a full-scan log, a queued
#: ``release-group`` search sat pending for minutes while P1/P2 lookups kept
#: being served, the album enrich phase blew its 120 s budget and was
#: abandoned — and the retry queued another one behind it. A row older than
#: this is served first (oldest first); fresh rows keep strict priority order.
PENDING_AGING_SECONDS = 120.0


def peek_next_pending() -> dict[str, Any] | None:
    aged_before = _utcnow() - timedelta(seconds=PENDING_AGING_SECONDS)
    try:
        with _queue_dispatcher_session() as session:
            row = session.execute(
                text(
                    "SELECT request_id, priority, endpoint, params, timeout, status "
                    "FROM musicbrainz_request_queue "
                    "WHERE status = 'pending' "
                    "ORDER BY "
                    "  CASE WHEN created_at IS NOT NULL AND created_at <= :aged_before "
                    "       THEN 0 ELSE 1 END ASC, "
                    "  CASE WHEN created_at IS NOT NULL AND created_at <= :aged_before "
                    "       THEN created_at END ASC, "
                    "  priority ASC, created_at ASC, request_id ASC "
                    "LIMIT 1"
                ),
                {"aged_before": aged_before},
            ).mappings().first()
        return dict(row) if row else None
    except Exception:
        return None


def running_request(*, lease_seconds: float | None = None) -> dict[str, Any] | None:
    """Return the live claimed request, if any.

    Used so (a) a foreground WebUI call can bypass a slow background row, and
    (b) a caller waiting in the queue can log WHICH request currently holds
    the global execution slot. Stale or future-dated legacy timestamps are
    ignored so a crashed worker cannot block the queue.
    """
    now = _utcnow()
    lease = running_lease_seconds() if lease_seconds is None else float(lease_seconds)
    stale_before = now - timedelta(seconds=lease)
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


def running_request_exists(*, lease_seconds: float | None = None) -> bool:
    """True while another process/worker has a live claimed request."""
    return running_request(lease_seconds=lease_seconds) is not None


def claim_request(request_id: str, *, lease_seconds: float | None = None) -> bool:
    now = _utcnow()
    lease = running_lease_seconds() if lease_seconds is None else float(lease_seconds)
    stale_before = now - timedelta(seconds=lease)
    future_limit = now + _FUTURE_SKEW
    started_at_mono = time.monotonic()
    try:
        with _queue_dispatcher_session() as session:
            if session.get_bind().dialect.name == "postgresql":
                # Serialise competing dispatcher processes: the NOT EXISTS
                # check alone is not atomic across workers at READ COMMITTED.
                session.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": 0x4D425155455545},
                )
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
            claimed = int(result.rowcount or 0) > 0
        elapsed = time.monotonic() - started_at_mono
        if elapsed > 2.0:
            logger.warning(
                "MusicBrainz queue claim was slow",
                extra={
                    "request_id": request_id,
                    "elapsed_s": round(elapsed, 2),
                    "claimed": claimed,
                },
            )
        return claimed
    except Exception as exc:
        logger.warning(
            "MusicBrainz queue claim failed",
            extra={"request_id": request_id, "error": str(exc)},
        )
        return False


def complete_request(
    request_id: str,
    result: str | None,
    *,
    error: str | None = None,
) -> bool:
    """Mark a claimed row done/failed with retry and explicit failure logging.

    A swallowed UPDATE error used to leave a successfully executed request in
    ``status='running'`` until its execution lease expired, which blocked every
    new MusicBrainz search behind it for two minutes. Transient DB failures are
    now retried and reported; the dispatcher can also force-complete a row if
    its status was changed while the HTTP call was in flight.
    """
    status = "failed" if error else "done"
    params = {
        "request_id": request_id,
        "status": status,
        "result": result,
        "error": error,
        "completed_at": _utcnow(),
    }
    started_at_mono = time.monotonic()
    for attempt in range(3):
        try:
            with _queue_dispatcher_session() as session:
                result_obj = session.execute(
                    text(
                        "UPDATE musicbrainz_request_queue "
                        "SET status = :status, result = :result, error = :error, "
                        "    completed_at = :completed_at "
                        "WHERE request_id = :request_id AND status = 'running'"
                    ),
                    params,
                )
                rowcount = int(result_obj.rowcount or 0)
                session.commit()
                if rowcount > 0:
                    elapsed = time.monotonic() - started_at_mono
                    if elapsed > 2.0:
                        logger.warning(
                            "MusicBrainz queue completion was slow",
                            extra={
                                "request_id": request_id,
                                "elapsed_s": round(elapsed, 2),
                            },
                        )
                    return True
                current = session.execute(
                    text(
                        "SELECT status FROM musicbrainz_request_queue "
                        "WHERE request_id = :request_id"
                    ),
                    {"request_id": request_id},
                ).scalar()
                current_status = str(current or "").strip().lower()
                if current_status in ("done", "failed", "cancelled"):
                    return True
                logger.warning(
                    "MusicBrainz queue completion did not match a running row",
                    extra={
                        "request_id": request_id,
                        "current_status": current_status,
                    },
                )
        except Exception as exc:
            logger.warning(
                "MusicBrainz queue completion failed; retrying",
                extra={
                    "request_id": request_id,
                    "attempt": attempt + 1,
                    "elapsed_s": round(time.monotonic() - started_at_mono, 2),
                    "error": str(exc),
                },
            )
        if attempt < 2:
            time.sleep(0.25 * (attempt + 1))
    return False


def force_complete_request(
    request_id: str,
    result: str | None,
    *,
    error: str | None = None,
) -> bool:
    """Last-resort completion when the normal guarded update fails."""
    try:
        with _queue_dispatcher_session() as session:
            result_obj = session.execute(
                text(
                    "UPDATE musicbrainz_request_queue "
                    "SET status = :status, result = :result, error = :error, "
                    "    completed_at = :completed_at "
                    "WHERE request_id = :request_id"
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
    except Exception as exc:
        logger.warning(
            "MusicBrainz queue force-completion failed",
            extra={"request_id": request_id, "error": str(exc)},
        )
        return False


def try_get_request(request_id: str) -> tuple[dict[str, Any] | None, bool]:
    """Return ``(row, read_ok)``.

    ``read_ok=False`` means the read itself failed (transient DB error) and is
    deliberately distinct from ``(None, True)`` — a confirmed absent row.

    Reads go through the dedicated dispatcher session (same pool that claims
    and completes rows). The main ``db_session()`` fail-fasts with
    ``DatabaseUnavailable`` while its outage breaker is open; during that
    recovery window a dispatcher-completed row was invisible to the waiter,
    which logged ``status='unreadable'`` for 90s after the request had already
    returned ``outcome='ok'``.
    """
    try:
        with _queue_dispatcher_session() as session:
            row = session.execute(
                text(
                    "SELECT request_id, priority, endpoint, params, timeout, status, "
                    "       result, error, created_at, started_at, completed_at "
                    "FROM musicbrainz_request_queue WHERE request_id = :request_id"
                ),
                {"request_id": request_id},
            ).mappings().first()
        return (dict(row) if row else None), True
    except Exception:
        return None, False


def get_request(request_id: str) -> dict[str, Any] | None:
    row, _read_ok = try_get_request(request_id)
    return row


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
        with _queue_dispatcher_session() as session:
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
