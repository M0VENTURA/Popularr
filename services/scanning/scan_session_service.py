"""DB-backed scan lease and session registry.

Replaces the process-local ``runtime_state`` guard and host-local advisory
``scan_start_lock`` file lock with ONE cross-process source of truth:

* ``scan_leases`` — one row per scan family (``lock_key``). Claiming is an
  atomic conditional UPDATE/INSERT, so two Hypercorn workers (or a worker and
  the scheduler) cannot both own the family.
* ``scan_sessions`` — one row per scan run, keyed by ``session_id``. Progress
  writes, stop requests and ``scan_history`` rows are keyed by that id, so an
  older run can never overwrite or stop a newer run of the same scan type.

Liveness is the lease: each running session heartbeats (progress writes and the
scan heartbeat thread) to extend ``lease_expires_at``. A dead worker stops
heartbeating, the lease expires, and the next claim or reconciliation reclaims
it. No timestamps heuristic (6h / 900s) is used to decide liveness.
"""

from __future__ import annotations

import contextvars
import os
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import structlog
from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError

from db.engine import db_session
from db.models import ScanLease, ScanSession, ScanState
from services.scanning.scan_types import (
    lock_key_for,
    session_scan_type_for,
)

logger = structlog.get_logger(__name__)

#: Session statuses that still own a lease / may be stopped.
ACTIVE_STATUSES: frozenset[str] = frozenset({"starting", "running", "stopping"})
TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"completed", "failed", "stopped", "deferred", "interrupted", "stale"}
)

DEFAULT_LEASE_SECONDS = 300.0
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 15.0


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name) or "")
        if value > 0:
            return value
    except (TypeError, ValueError):
        pass
    return default


def lease_seconds() -> float:
    return _env_float("SCAN_SESSION_LEASE_SECONDS", DEFAULT_LEASE_SECONDS)


def heartbeat_interval_seconds() -> float:
    return _env_float(
        "SCAN_SESSION_HEARTBEAT_SECONDS", DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc_naive(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _now_naive() -> datetime:
    return _utcnow().replace(tzinfo=None)


def _owner_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{threading.get_ident()}"


# -------------------------------------------------------------------------
# Session context — carries the owning session id to progress/history/stop code
# -------------------------------------------------------------------------

_SESSION_CONTEXT: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "popularr_scan_session_id", default=None
)


def current_scan_session_id() -> str | None:
    """The session id bound to the current execution context, if any."""
    return _SESSION_CONTEXT.get()


@contextmanager
def bind_scan_session(session_id: str | None) -> Iterator[str | None]:
    """Bind ``session_id`` to the current thread/context for the duration."""
    token = _SESSION_CONTEXT.set(str(session_id) if session_id else None)
    try:
        yield session_id
    finally:
        _SESSION_CONTEXT.reset(token)


# -------------------------------------------------------------------------
# Claim / release / heartbeat
# -------------------------------------------------------------------------

def _expire_sessions_locked(
    session,
    now: datetime,
    *,
    lock_key: str | None = None,
    force_active: bool = False,
) -> list[str]:
    """Mark sessions whose lease is gone as interrupted; release their rows.

    Runs inside the caller's transaction so claim/reconcile never nest DB
    sessions (the in-memory SQLite test harness shares one connection).

    ``force_active`` reclaims every active session regardless of its lease
    expiry. Boot/crash recovery passes it because no worker from a previous
    process can still own a session: the old lease stays "fresh" for its full
    TTL, which otherwise left the scan showing as running in the dashboard.
    """
    query = session.query(ScanSession).filter(
        ScanSession.status.in_(tuple(ACTIVE_STATUSES))
    )
    if lock_key:
        query = query.filter(ScanSession.lock_key == lock_key)
    expired_ids: list[str] = []
    for row in query.all():
        expires = _as_utc_naive(row.lease_expires_at)
        if (
            not force_active
            and expires is not None
            and expires > _now_naive()
        ):
            continue
        row.status = "interrupted"
        row.completed_at = now
        row.stop_requested = False
        expired_ids.append(row.session_id)

    if expired_ids:
        for state in (
            session.query(ScanState)
            .filter(ScanState.session_id.in_(expired_ids))
            .all()
        ):
            state.is_running = False
            state.stop_requested = False
            if state.status in {"running", "starting", "stopping", "stop_requested"}:
                state.status = "interrupted"

    # Any lease row that is expired (or whose session just expired) is free.
    for lease in session.query(ScanLease).all():
        lease_expiry = _as_utc_naive(lease.expires_at)
        if lease.session_id in expired_ids or lease_expiry is None or lease_expiry <= _now_naive():
            session.delete(lease)
    return expired_ids


def claim_scan_session(
    scan_type: str,
    *,
    lock_key: str | None = None,
    owner: str | None = None,
    lease_seconds_override: float | None = None,
) -> ScanSession | None:
    """Atomically claim the scan-family lease and create a session row.

    Returns the new ``ScanSession`` when this caller owns the family, ``None``
    when another live session holds it (or the database is unavailable).
    """
    canonical = session_scan_type_for(scan_type)
    key = str(lock_key or lock_key_for(canonical) or "global")
    sid = uuid.uuid4().hex
    who = owner or _owner_id()
    now = _utcnow()
    ttl = float(lease_seconds_override or lease_seconds())
    expires = now + timedelta(seconds=ttl)

    try:
        with db_session() as session:
            expired_ids = _expire_sessions_locked(session, now, lock_key=key)
            if expired_ids:
                logger.warning(
                    "Reclaimed expired scan session(s)",
                    lock_key=key,
                    count=len(expired_ids),
                    sessions=expired_ids[:5],
                )
                # Flush the deleted lease rows before the conditional UPDATE,
                # otherwise the identity map can still serve the stale row.
                session.flush()

            claimed = False
            result = session.execute(
                update(ScanLease)
                .where(ScanLease.lock_key == key)
                .where(
                    or_(
                        ScanLease.expires_at.is_(None),
                        ScanLease.expires_at <= now,
                    )
                )
                .values(
                    session_id=sid,
                    owner=who,
                    acquired_at=now,
                    heartbeat_at=now,
                    expires_at=expires,
                )
            )
            if result.rowcount == 1:
                claimed = True
            else:
                held = session.get(ScanLease, key)
                if held is None:
                    session.add(
                        ScanLease(
                            lock_key=key,
                            session_id=sid,
                            owner=who,
                            acquired_at=now,
                            heartbeat_at=now,
                            expires_at=expires,
                        )
                    )
                    try:
                        session.flush()
                        claimed = True
                    except IntegrityError:
                        session.rollback()
                        claimed = False
                elif held.session_id == sid:
                    claimed = True
                else:
                    claimed = False

            if not claimed:
                return None

            row = ScanSession(
                session_id=sid,
                lock_key=key,
                scan_type=canonical,
                status="starting",
                stop_requested=False,
                owner=who,
                started_at=now,
                heartbeat_at=now,
                lease_expires_at=expires,
                current_artist=None,
                progress={},
                checkpoint={},
                extra_data={},
            )
            session.add(row)

            state = session.query(ScanState).filter_by(scan_type=canonical).first()
            if state is None:
                state = ScanState(scan_type=canonical)
                session.add(state)
            # Do NOT mark this row running here. The canonical session type is a
            # lock/label (e.g. an artist scan claims "full_scan") and is not
            # necessarily the progress row the pipeline writes (an artist scan
            # writes "popularity_scan"). Flipping ``full_scan.is_running`` True
            # resurrected the previous full scan's extra_data (stale artist /
            # item / counters) and showed a phantom "Full Scan" row for the
            # whole artist scan. The pipeline's own progress writer marks the
            # row it owns running; stamping the session id here still blocks a
            # stale writer from an older session from overwriting the row.
            state.session_id = sid
            state.stop_requested = False

            logger.info(
                "Scan session claimed",
                scan_type=canonical,
                lock_key=key,
                session_id=sid,
                owner=who,
            )
            session.flush()
            return row
    except Exception as exc:
        logger.warning(
            "Scan session claim failed",
            scan_type=canonical,
            lock_key=key,
            error=str(exc),
        )
        return None


_HEARTBEAT_LOCK = threading.Lock()
_last_heartbeat_written: dict[str, float] = {}


def heartbeat_scan_session(
    session_id: str | None,
    *,
    force: bool = False,
    lease_seconds_override: float | None = None,
) -> bool:
    """Extend the lease for ``session_id``.

    Returns ``False`` when the lease is no longer owned by this session (it was
    reclaimed/released) — the worker should unwind. Transient DB errors are
    fail-open (``True``) so a database blip never aborts a running scan on its
    own; ownership is checked again on the next successful heartbeat.
    """
    if not session_id:
        return False
    now_mono = time.monotonic()
    if not force:
        with _HEARTBEAT_LOCK:
            last = _last_heartbeat_written.get(session_id)
            if last is not None and (now_mono - last) < heartbeat_interval_seconds():
                return True

    now = _utcnow()
    ttl = float(lease_seconds_override or lease_seconds())
    expires = now + timedelta(seconds=ttl)
    try:
        with db_session() as session:
            row = session.get(ScanSession, session_id)
            if row is None or (row.status or "") in TERMINAL_STATUSES:
                return False
            lease = (
                session.query(ScanLease)
                .filter(ScanLease.session_id == session_id)
                .first()
            )
            if lease is None:
                return False
            row.heartbeat_at = now
            row.lease_expires_at = expires
            if row.status in {None, "starting"}:
                row.status = "running"
            lease.heartbeat_at = now
            lease.expires_at = expires
        with _HEARTBEAT_LOCK:
            _last_heartbeat_written[session_id] = now_mono
        return True
    except Exception as exc:
        logger.debug(
            "Scan heartbeat failed — leaving session lease unchanged",
            session_id=session_id,
            error=str(exc),
        )
        return True


def release_scan_session(
    session_id: str | None,
    *,
    status: str | None = None,
    forgot_heartbeat: bool = True,
) -> None:
    """End a session and release its lease (only if this session owns it)."""
    if not session_id:
        return
    if forgot_heartbeat:
        with _HEARTBEAT_LOCK:
            _last_heartbeat_written.pop(session_id, None)

    now = _utcnow()
    try:
        with db_session() as session:
            row = session.get(ScanSession, session_id)
            if row is None:
                return
            terminal = str(status or "").strip().lower()
            if not terminal or terminal not in TERMINAL_STATUSES:
                terminal = "stopped" if row.stop_requested else "completed"
            row.status = terminal
            row.completed_at = now
            row.stop_requested = False

            projected_status = {
                "completed": "idle",
                "failed": "failed",
                "stopped": "stopped",
                "deferred": "idle",
                "interrupted": "interrupted",
                "stale": "interrupted",
            }.get(terminal, "idle")
            for state in (
                session.query(ScanState)
                .filter(ScanState.session_id == session_id)
                .all()
            ):
                state.is_running = False
                state.stop_requested = False
                state.status = projected_status

            lease = (
                session.query(ScanLease)
                .filter(ScanLease.lock_key == row.lock_key)
                .first()
            )
            if lease is not None and lease.session_id == session_id:
                session.delete(lease)

            logger.info(
                "Scan session released",
                session_id=session_id,
                scan_type=row.scan_type,
                status=terminal,
            )
    except Exception as exc:
        logger.warning(
            "Scan session release failed",
            session_id=session_id,
            error=str(exc),
        )


# -------------------------------------------------------------------------
# Queries / liveness
# -------------------------------------------------------------------------

def active_scan_session(
    scan_type: str | None = None, *, lock_key: str | None = None
) -> ScanSession | None:
    """Return the live session for ``scan_type`` (or ``lock_key``), if any."""
    try:
        with db_session() as session:
            query = session.query(ScanSession).filter(
                ScanSession.status.in_(tuple(ACTIVE_STATUSES))
            )
            if lock_key:
                query = query.filter(ScanSession.lock_key == lock_key)
            if scan_type:
                canonical = session_scan_type_for(scan_type)
                # ``active_scan_session(scan_type)`` means "a session for this
                # scan type"; for a family query pass ``lock_key`` instead.
                query = query.filter(ScanSession.scan_type == canonical)
            row = query.order_by(ScanSession.started_at.desc()).first()
            if row is None:
                return None
            expires = _as_utc_naive(row.lease_expires_at)
            if expires is not None and expires <= _now_naive():
                return None
            return row
    except Exception as exc:
        logger.debug("Active scan session lookup failed", error=str(exc))
        return None


def list_active_scan_sessions() -> list[ScanSession]:
    try:
        now_naive = _now_naive()
        with db_session() as session:
            rows = (
                session.query(ScanSession)
                .filter(ScanSession.status.in_(tuple(ACTIVE_STATUSES)))
                .order_by(ScanSession.started_at.desc())
                .all()
            )
            live: list[ScanSession] = []
            for row in rows:
                expires = _as_utc_naive(row.lease_expires_at)
                if expires is None or expires > now_naive:
                    live.append(row)
            return live
    except Exception as exc:
        logger.debug("Active scan session listing failed", error=str(exc))
        return []


def scan_session_is_live(row: ScanSession | dict[str, Any] | None) -> bool:
    """True when the session is active and its lease has not expired."""
    if row is None:
        return False
    if isinstance(row, dict):
        status = row.get("status")
        expires = _as_utc_naive(row.get("lease_expires_at"))
    else:
        status = row.status
        expires = _as_utc_naive(row.lease_expires_at)
    if (status or "") not in ACTIVE_STATUSES:
        return False
    return expires is not None and expires > _now_naive()


def session_is_live(session_id: str | None) -> bool:
    if not session_id:
        return False
    try:
        with db_session() as session:
            row = session.get(ScanSession, session_id)
            return scan_session_is_live(row)
    except Exception:
        return False


# -------------------------------------------------------------------------
# Stop ownership
# -------------------------------------------------------------------------

def request_stop_session(
    scan_type: str | None, *, session_id: str | None = None
) -> str | None:
    """Set ``stop_requested`` on ONE session; returns its id (or None).

    The stop is scoped to the active session instead of the scan-type row, so a
    late stop click from an old run cannot abort the next run.
    """
    try:
        with db_session() as session:
            target: ScanSession | None = None
            if session_id:
                target = session.get(ScanSession, session_id)
            elif scan_type:
                canonical = session_scan_type_for(scan_type)
                target = (
                    session.query(ScanSession)
                    .filter(
                        ScanSession.scan_type == canonical,
                        ScanSession.status.in_(tuple(ACTIVE_STATUSES)),
                    )
                    .order_by(ScanSession.started_at.desc())
                    .first()
                )
            if target is None:
                return None
            target.stop_requested = True
            if target.status in {"starting", "running"}:
                target.status = "stopping"

            state = (
                session.query(ScanState)
                .filter_by(scan_type=target.scan_type)
                .first()
            )
            if state is not None and (
                not state.session_id or state.session_id == target.session_id
            ):
                state.stop_requested = True
                state.session_id = target.session_id
                if state.is_running:
                    state.status = "stopping"
            logger.info(
                "Stop requested for scan session",
                session_id=target.session_id,
                scan_type=target.scan_type,
            )
            return target.session_id
    except Exception as exc:
        logger.warning(
            "Failed to request session stop",
            scan_type=scan_type,
            session_id=session_id,
            error=str(exc),
        )
        return None


def stop_requested_for_session(session_id: str | None) -> bool | None:
    """True/False for a specific session, or None when it cannot be read."""
    if not session_id:
        return None
    try:
        with db_session() as session:
            row = session.get(ScanSession, session_id)
            if row is None:
                return False
            return bool(row.stop_requested) or row.status in {
                "stopping",
                "stop_requested",
            }
    except Exception:
        return None


def clear_stop_for_session(session_id: str | None) -> None:
    if not session_id:
        return
    try:
        with db_session() as session:
            row = session.get(ScanSession, session_id)
            if row is not None:
                row.stop_requested = False
                if row.status in {"stopping", "stop_requested"}:
                    row.status = "running"
            state = (
                session.query(ScanState)
                .filter(ScanState.session_id == session_id)
                .first()
            )
            if state is not None:
                state.stop_requested = False
                if state.status in {"stopping", "stop_requested"}:
                    state.status = "running" if state.is_running else "idle"
    except Exception as exc:
        logger.debug("Failed to clear session stop", error=str(exc))


# -------------------------------------------------------------------------
# Reconciliation / crash recovery
# -------------------------------------------------------------------------

def reconcile_expired_scan_sessions(
    *, fail_all_orphaned_history: bool = False, force_active: bool = False
) -> int:
    """Reclaim every expired lease/session and repair projections.

    Startup calls this to recover from a crash/reboot. Claim and the
    ``/scan/clear-stuck`` route also call it (with
    ``fail_all_orphaned_history=False`` so an unrelated live session's
    ``started`` history row is never failed).

    ``force_active`` interrupts all still-active sessions regardless of their
    lease expiry — only valid for boot/crash recovery where no worker from the
    previous process can still be alive.
    """
    now = _utcnow()
    interrupted_ids: list[str] = []
    try:
        with db_session() as session:
            interrupted_ids = _expire_sessions_locked(
                session, now, force_active=force_active
            )

            live_ids = {
                sid
                for sid, in session.query(ScanSession.session_id)
                .filter(ScanSession.status.in_(tuple(ACTIVE_STATUSES)))
                .all()
            }
            # Legacy / orphaned running rows not backed by a live session.
            for state in (
                session.query(ScanState).filter(ScanState.is_running.is_(True)).all()
            ):
                if state.session_id and state.session_id in live_ids:
                    continue
                state.is_running = False
                state.stop_requested = False
                state.status = "interrupted"

            # Stale stop flags on idle rows must not abort the next scan.
            for state in (
                session.query(ScanState)
                .filter(
                    ScanState.is_running.is_(False),
                    ScanState.stop_requested.is_(True),
                )
                .all()
            ):
                state.stop_requested = False
                if state.status == "stop_requested":
                    state.status = "idle"
    except Exception as exc:
        logger.warning(
            "Failed to reconcile expired scan sessions", error=str(exc)
        )
        return 0

    try:
        from services.scanning.scan_history_service import (
            fail_orphaned_started_scans,
        )

        if fail_all_orphaned_history or interrupted_ids:
            fail_orphaned_started_scans(
                only_sessions=None if fail_all_orphaned_history else set(interrupted_ids)
            )
    except Exception as exc:
        logger.debug("Orphaned scan history cleanup skipped", error=str(exc))

    return len(interrupted_ids)


# -------------------------------------------------------------------------
# Legacy file-lock facade helpers
# -------------------------------------------------------------------------

def claim_legacy_lock(lock_key: str, scan_type: str = "legacy_lock") -> str | None:
    """Claim a bare lease row for the legacy lock API; returns session id."""
    row = claim_scan_session(scan_type, lock_key=lock_key)
    return row.session_id if row is not None else None
