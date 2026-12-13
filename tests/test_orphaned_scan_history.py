"""A scan killed by a crash/DB restart must be marked FAILED on the next boot.

REPORTED: Corrs / Creepshow / Dark Element scans stopped at 14:02:26 with no
completion. ``reset_stale_scan_states`` cleared the ``scan_states`` "running"
flag but left their ``scan_history`` rows as ``started`` for ever, so the
dashboard rendered them as completed and nothing recorded that they were
interrupted.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from db.engine import db_session


@pytest.fixture(autouse=True)
def _clean_scan_history():
    with db_session() as session:
        session.execute(text("DELETE FROM scan_history"))
        session.commit()
    yield


def _insert_scan(
    status: str,
    message: str = "full scan",
    *,
    scan_type: str = "all",
    artist: str | None = "_SCAN_SESSION_",
) -> None:
    with db_session() as session:
        session.execute(
            text(
                "INSERT INTO scan_history (scan_type, artist, album, status, message, started_at)"
                " VALUES (:scan_type, :artist, 'all', :status, :message, CURRENT_TIMESTAMP)"
            ),
            {
                "scan_type": scan_type,
                "artist": artist,
                "status": status,
                "message": message,
            },
        )
        session.commit()


def _rows() -> list[tuple]:
    with db_session() as session:
        return session.execute(
            text("SELECT status, message, completed_at FROM scan_history ORDER BY id")
        ).fetchall()


def test_started_rows_are_marked_failed_with_the_restart_reason():
    from services.scanning.scan_history_service import fail_orphaned_started_scans

    _insert_scan("started", "full scan started")

    assert fail_orphaned_started_scans() == 1

    status, message, completed_at = _rows()[0]
    assert status == "failed"
    assert "process/DB restart" in message
    assert completed_at is not None


def test_an_orphaned_navidrome_import_is_deferred_not_failed():
    """A restart interrupts the import; it is retryable, not a red failure."""
    from services.scanning.scan_history_service import fail_orphaned_started_scans

    _insert_scan(
        "started",
        "Navidrome import (mode=all)",
        scan_type="navidrome",
        artist=None,
    )

    assert fail_orphaned_started_scans() == 1

    status, message, completed_at = _rows()[0]
    assert status == "deferred"
    assert "retry" in message.lower()
    assert completed_at is not None


def test_completed_rows_are_untouched():
    from services.scanning.scan_history_service import fail_orphaned_started_scans

    _insert_scan("completed", "full scan complete")

    assert fail_orphaned_started_scans() == 0
    assert _rows()[0][0] == "completed"


def test_is_idempotent():
    from services.scanning.scan_history_service import fail_orphaned_started_scans

    _insert_scan("started")
    assert fail_orphaned_started_scans() == 1
    assert fail_orphaned_started_scans() == 0
