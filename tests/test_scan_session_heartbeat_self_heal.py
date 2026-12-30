"""Regression tests for DB-backed scan leases, heartbeats and self-heal."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from db.engine import db_session


@pytest.fixture(autouse=True)
def _clean_scan_registry():
    with db_session() as session:
        for table in ("scan_leases", "scan_sessions", "scan_states", "scan_history"):
            session.execute(text(f"DELETE FROM {table}"))
    yield


def _expire_session(session_id: str, *, seconds_ago: float = 3600.0) -> None:
    stale = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    with db_session() as session:
        session.execute(
            text(
                "UPDATE scan_sessions SET lease_expires_at = :stale "
                "WHERE session_id = :sid"
            ),
            {"stale": stale.replace(tzinfo=None), "sid": session_id},
        )
        session.execute(
            text(
                "UPDATE scan_leases SET expires_at = :stale "
                "WHERE session_id = :sid"
            ),
            {"stale": stale.replace(tzinfo=None), "sid": session_id},
        )


def test_expired_lease_is_reclaimed_and_next_claim_succeeds():
    from services.scanning.scan_history_service import record_scan
    from services.scanning.scan_session_service import (
        claim_scan_session,
        reconcile_expired_scan_sessions,
    )
    from services.scanning.scan_state import read_progress_file

    first = claim_scan_session("full_scan")
    assert first is not None
    record_scan(
        "full_scan",
        "started",
        message="start",
        artist="_SCAN_SESSION_",
        session_id=first.session_id,
    )
    # The worker wrote progress and then died without releasing.
    with db_session() as session:
        session.execute(
            text(
                "UPDATE scan_states SET is_running = TRUE, stop_requested = TRUE, "
                "status = 'running' WHERE scan_type = 'full_scan'"
            )
        )

    _expire_session(first.session_id)

    interrupted = reconcile_expired_scan_sessions()
    assert interrupted == 1

    with db_session() as session:
        status = session.execute(
            text("SELECT status FROM scan_sessions WHERE session_id = :sid"),
            {"sid": first.session_id},
        ).scalar()
        lease_count = session.execute(text("SELECT COUNT(*) FROM scan_leases")).scalar()
        hist = session.execute(
            text(
                "SELECT status FROM scan_history WHERE session_id = :sid"
            ),
            {"sid": first.session_id},
        ).scalar()
    assert status == "interrupted"
    assert lease_count == 0
    assert hist == "failed"

    state = read_progress_file("full_scan")
    assert state.get("is_running") is False
    assert state.get("stop_requested") is False

    second = claim_scan_session("full_scan")
    assert second is not None, "expired lease must be reclaimable by the next scan"
    assert second.session_id != first.session_id


def test_fresh_heartbeat_extends_lease_and_survives_reconcile():
    from services.scanning.scan_session_service import (
        claim_scan_session,
        heartbeat_scan_session,
        reconcile_expired_scan_sessions,
        scan_session_is_live,
    )

    session_row = claim_scan_session("popularity_scan")
    assert session_row is not None
    before = session_row.lease_expires_at

    assert heartbeat_scan_session(session_row.session_id, force=True) is True

    with db_session() as db:
        after = db.execute(
            text(
                "SELECT lease_expires_at FROM scan_sessions WHERE session_id = :sid"
            ),
            {"sid": session_row.session_id},
        ).scalar()
    assert after is not None
    from services.scanning.scan_session_service import _as_utc_naive

    before_naive = _as_utc_naive(before)
    after_naive = _as_utc_naive(after)
    assert before_naive is not None and after_naive is not None
    assert after_naive >= before_naive

    # Reconcile must not reclaim a fresh/live session.
    assert reconcile_expired_scan_sessions() == 0
    with db_session() as db:
        row = db.execute(
            text(
                "SELECT status, lease_expires_at FROM scan_sessions "
                "WHERE session_id = :sid"
            ),
            {"sid": session_row.session_id},
        ).fetchone()
    assert row is not None and row[0] in {"starting", "running"}
    assert scan_session_is_live(
        {"status": row[0], "lease_expires_at": row[1]}
    ) is True


def test_heartbeat_returns_false_when_lease_ownership_is_lost():
    from services.scanning.scan_session_service import (
        claim_scan_session,
        heartbeat_scan_session,
    )

    session_row = claim_scan_session("library")
    assert session_row is not None
    # Simulate a successor having stolen the lease row.
    with db_session() as session:
        session.execute(
            text(
                "UPDATE scan_leases SET session_id = 'intruder' "
                "WHERE lock_key = 'global'"
            )
        )
    assert heartbeat_scan_session(session_row.session_id, force=True) is False


def test_stale_stop_flag_on_old_session_never_stops_a_new_session():
    from services.scanning.scan_session_service import (
        claim_scan_session,
        reconcile_expired_scan_sessions,
        request_stop_session,
        stop_requested_for_session,
    )

    old = claim_scan_session("full_scan")
    assert old is not None
    assert request_stop_session("full_scan") == old.session_id
    assert stop_requested_for_session(old.session_id) is True

    _expire_session(old.session_id)
    reconcile_expired_scan_sessions()

    new = claim_scan_session("full_scan")
    assert new is not None
    assert new.stop_requested is False
    assert stop_requested_for_session(new.session_id) is False
    # A stop request now belongs to the NEW active session, not the old one.
    assert request_stop_session("full_scan") == new.session_id
    assert stop_requested_for_session(new.session_id) is True
    assert stop_requested_for_session(old.session_id) is False


def test_scan_state_is_live_uses_lease_when_session_id_present():
    from services.scanning.scan_session_service import claim_scan_session
    from services.scanning.scan_state import scan_state_is_live

    session_row = claim_scan_session("singles_scan")
    assert session_row is not None
    with db_session() as db:
        row = db.execute(
            text(
                "SELECT status, lease_expires_at FROM scan_sessions "
                "WHERE session_id = :sid"
            ),
            {"sid": session_row.session_id},
        ).fetchone()

    live_state = {
        "is_running": True,
        "session_id": session_row.session_id,
        "status": row[0],
        "lease_expires_at": row[1],
        # Even an ancient updated_at must NOT decide liveness once a lease exists.
        "last_updated": "2000-01-01T00:00:00",
    }
    assert scan_state_is_live(live_state) is True

    # Liveness is the DB lease: expire it and the same snapshot is stale.
    _expire_session(session_row.session_id)
    assert scan_state_is_live(live_state) is False


def test_boot_reset_reclaims_an_unexpired_lease_from_a_previous_process():
    """A scan interrupted by a restart must not stay 'running' until its lease TTL.

    The old 300s lease is still valid after a reboot, so lease-based
    reconciliation alone left ``scan_states.is_running`` true and the dashboard
    showed the dead scan as active. Boot-time reset must force-reclaim active
    sessions regardless of the remaining lease.
    """
    from services.scanning.scan_session_service import (
        bind_scan_session,
        claim_scan_session,
    )
    from services.scanning.scan_state import (
        read_progress_file,
        reset_stale_scan_states,
        write_progress_with_current_artist,
    )

    session_row = claim_scan_session("full_scan")
    assert session_row is not None

    with bind_scan_session(session_row.session_id):
        write_progress_with_current_artist(
            "full_scan", "full_scan", True, extra={"status": "running"}
        )

    assert read_progress_file("full_scan").get("is_running") is True

    # No _expire_session call: the lease is fresh, as it is right after a reboot.
    assert reset_stale_scan_states() == 1

    state = read_progress_file("full_scan")
    assert state.get("is_running") is False
    assert state.get("stop_requested") is False
    with db_session() as db:
        status = db.execute(
            text("SELECT status FROM scan_sessions WHERE session_id = :sid"),
            {"sid": session_row.session_id},
        ).scalar()
        lease_count = db.execute(text("SELECT COUNT(*) FROM scan_leases")).scalar()
    assert status == "interrupted"
    assert lease_count == 0


def test_claiming_an_artist_scan_does_not_resurrect_the_stale_full_scan_row():
    """A targeted artist scan must not make the old ``full_scan`` row active.

    Artist scans claim the canonical session type ``full_scan`` (the
    ``artist`` session alias) but write their progress to ``popularity_scan``.
    The claim used to flip ``full_scan.is_running`` true without clearing its
    ``extra_data``, so the previous full scan's artist/item/counters reappeared
    in Active Progress for the whole artist scan.
    """
    from services.scanning.pipelines.progress_service import get_scan_progress
    from services.scanning.scan_session_service import claim_scan_session
    from services.scanning.scan_state import read_progress_file

    with db_session() as db:
        db.execute(
            text(
                "INSERT INTO scan_states "
                "(scan_type, is_running, status, extra_data, current_artist) "
                "VALUES ('full_scan', FALSE, 'interrupted', :extra, "
                "'Nine Inch Nails')"
            ),
            {
                "extra": (
                    '{"current_item": "Nine Inch Nails - Things Falling Apart", '
                    '"percent_complete": 40, "processed_items": 38, '
                    '"total_items": 513, "current_stage": "Singles Detection"}'
                )
            },
        )
        db.commit()

    session_row = claim_scan_session("artist")
    assert session_row is not None
    assert session_row.scan_type == "full_scan"

    state = read_progress_file("full_scan")
    assert state.get("is_running") is False, (
        "claiming an artist scan must not make the full_scan row look active"
    )
    assert get_scan_progress()["active_scans"] == [], (
        "the stale full scan must not appear in Active Progress"
    )
