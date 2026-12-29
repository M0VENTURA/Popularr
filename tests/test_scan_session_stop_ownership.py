"""Regression tests for scan stop ownership and lease retention."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from db.engine import db_session


@pytest.fixture(autouse=True)
def _clean_scan_registry():
    with db_session() as session:
        for table in ("scan_leases", "scan_sessions", "scan_states", "scan_history"):
            session.execute(text(f"DELETE FROM {table}"))
    yield


def test_stop_flags_only_the_target_session_and_spares_siblings():
    from services.scanning.scan_session_service import (
        claim_scan_session,
        request_stop_session,
        stop_requested_for_session,
    )

    global_session = claim_scan_session("full_scan")
    nav_session = claim_scan_session("navidrome_scan")
    assert global_session is not None and nav_session is not None

    stopped = request_stop_session("full_scan")
    assert stopped == global_session.session_id
    assert stop_requested_for_session(global_session.session_id) is True
    assert stop_requested_for_session(nav_session.session_id) is False


def test_stopped_worker_keeps_its_lease_until_release():
    from services.scanning.scan_session_service import (
        claim_scan_session,
        release_scan_session,
        request_stop_session,
        stop_requested_for_session,
    )

    session_row = claim_scan_session("library")
    assert session_row is not None

    assert request_stop_session("library") == session_row.session_id
    assert stop_requested_for_session(session_row.session_id) is True

    # While the worker is winding down, its lease is still held: a second claim
    # must be refused until the worker's finally releases it.
    assert claim_scan_session("library") is None

    release_scan_session(session_row.session_id, status="stopped")
    assert stop_requested_for_session(session_row.session_id) is False

    next_session = claim_scan_session("library")
    assert next_session is not None
    assert next_session.session_id != session_row.session_id


def test_releasing_an_old_session_never_releases_a_successor_lease():
    from services.scanning.scan_session_service import claim_scan_session, release_scan_session
    from services.scanning.scan_session_service import heartbeat_scan_session

    first = claim_scan_session("full_scan")
    assert first is not None
    with db_session() as session:
        session.execute(
            text("UPDATE scan_leases SET session_id = 'successor' WHERE lock_key = 'global'")
        )
    # Releasing the old session must not delete a lease it no longer owns.
    release_scan_session(first.session_id, status="failed")
    with db_session() as session:
        owner = session.execute(
            text("SELECT session_id FROM scan_leases WHERE lock_key = 'global'")
        ).scalar()
    assert owner == "successor"
    assert heartbeat_scan_session(first.session_id, force=True) is False


@pytest.mark.asyncio
async def test_stop_one_route_flags_only_its_target_session(client):
    from services.scanning.scan_session_service import (
        claim_scan_session,
        stop_requested_for_session,
    )

    global_session = claim_scan_session("full_scan")
    nav_session = claim_scan_session("navidrome_scan")
    assert global_session is not None and nav_session is not None

    response = await client.post("/scan/stop-one", json={"scan_type": "full_scan"})
    assert response.status_code == 200
    assert stop_requested_for_session(global_session.session_id) is True
    assert stop_requested_for_session(nav_session.session_id) is False
