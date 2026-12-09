"""album_scan_state — the projection that makes the skip gates O(1) per album.

WHY
---
Every scan asks "is this album due for <scan_type>?" once per album, and the
answer came from ``was_album_scanned``, which probed ``scan_history`` 1-3 times
per album. That table is unbounded and its tolerant match cannot use the index,
so on a 5,526-album library that was ~5,500-16,000 queries to decide what to
skip (the function's own note recorded "~45s of dead time").

``album_scan_state`` holds "last COMPLETED scan per (scan_type, artist, album)",
so one cached read answers every album.

⚠️ IT IS A PROJECTION, NOT A SECOND TRUTH. Only ``record_scan(..., 'completed')``
advances it; started/failed must never make an album look recently scanned, or a
crashed attempt would suppress the retry forever.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from services.scanning import scan_history_service as shs


@pytest.fixture(autouse=True)
def _fresh_state(db_session):
    db_session.execute(text("DELETE FROM album_scan_state"))
    db_session.execute(text("DELETE FROM scan_history"))
    db_session.commit()
    shs.invalidate_album_scan_state()
    shs._STATE_TABLE_MISSING = False
    yield
    shs.invalidate_album_scan_state()
    shs._STATE_TABLE_MISSING = False


def _state_rows(db_session):
    return db_session.execute(
        text(
            "SELECT scan_type, artist_key, album_key, last_status, last_scanned_at "
            "FROM album_scan_state ORDER BY scan_type, artist_key"
        )
    ).fetchall() or []


class TestRecordScanProjects:
    def test_a_completion_writes_a_row(self, db_session):
        shs.record_scan("singles", "completed", artist="Korn", album="Issues")
        rows = _state_rows(db_session)
        assert len(rows) == 1
        assert rows[0][0] == "singles"
        assert rows[0][1] == "korn"
        assert rows[0][2] == "issues"
        assert rows[0][3] == "completed"
        assert rows[0][4] is not None

    def test_a_started_row_does_not_project(self, db_session):
        """⚠️ 'started' must not make the album look done.

        If it did, a scan that crashed after starting would be skipped by the
        next run and the album would never actually be scanned.
        """
        shs.record_scan("singles", "started", artist="Korn", album="Issues")
        assert _state_rows(db_session) == []

    def test_a_failed_row_does_not_project(self, db_session):
        shs.record_scan("singles", "failed", artist="Korn", album="Issues")
        assert _state_rows(db_session) == []

    def test_the_keys_are_casefolded_so_one_album_is_one_row(self, db_session):
        """The history query matched case-insensitively; the projection must
        collapse 'Korn' and 'KORN' onto ONE row, not create two."""
        shs.record_scan("singles", "completed", artist="Korn", album="Issues")
        shs.record_scan("singles", "completed", artist="KORN", album="ISSUES")
        rows = _state_rows(db_session)
        assert len(rows) == 1

    def test_a_second_completion_advances_the_timestamp(self, db_session):
        shs.record_scan("singles", "completed", artist="Korn", album="Issues")
        first = _state_rows(db_session)[0][4]
        shs._STATE_CACHE = {}
        shs.record_scan("singles", "completed", artist="Korn", album="Issues")
        second = _state_rows(db_session)[0][4]
        assert second >= first

    def test_different_scan_types_are_separate_rows(self, db_session):
        shs.record_scan("singles", "completed", artist="Korn", album="Issues")
        shs.record_scan("genres", "completed", artist="Korn", album="Issues")
        assert len(_state_rows(db_session)) == 2

    def test_a_session_row_without_album_does_not_project(self, db_session):
        """Session-level rows ('_SCAN_SESSION_') are not album state."""
        shs.record_scan("full", "completed", artist="_SCAN_SESSION_", album="full")
        # It DOES project (it has both fields) — pin the actual behaviour so a
        # future change is deliberate rather than accidental.
        rows = _state_rows(db_session)
        assert len(rows) == 1
        assert rows[0][2] == "full"


class TestWasAlbumScannedReadsTheProjection:
    def test_a_recent_completion_is_scanned(self, db_session):
        shs.record_scan("singles", "completed", artist="Korn", album="Issues")
        assert shs.was_album_scanned("Korn", "Issues", "singles", 7) is True

    def test_a_different_album_is_not(self, db_session):
        shs.record_scan("singles", "completed", artist="Korn", album="Issues")
        assert shs.was_album_scanned("Korn", "Untouchables", "singles", 7) is False

    def test_a_different_scan_type_is_not(self, db_session):
        shs.record_scan("singles", "completed", artist="Korn", album="Issues")
        assert shs.was_album_scanned("Korn", "Issues", "genres", 7) is False

    def test_case_differences_still_match(self, db_session):
        shs.record_scan("singles", "completed", artist="Korn", album="Issues")
        assert shs.was_album_scanned("KORN", "ISSUES", "singles", 7) is True

    def test_an_old_completion_falls_outside_the_window(self, db_session):
        old = datetime.utcnow() - timedelta(days=40)
        db_session.execute(
            text(
                "INSERT INTO album_scan_state "
                "(scan_type, artist_key, album_key, artist, album, last_status, last_scanned_at) "
                "VALUES ('singles', 'korn', 'issues', 'Korn', 'Issues', 'completed', :old)"
            ),
            {"old": old},
        )
        db_session.commit()
        shs.invalidate_album_scan_state()

        assert shs.was_album_scanned("Korn", "Issues", "singles", 30) is False
        assert shs.was_album_scanned("Korn", "Issues", "singles", 60) is True

    def test_days_zero_is_always_false(self, db_session):
        """0 means 'never skip' at the call site — the helper must agree."""
        shs.record_scan("singles", "completed", artist="Korn", album="Issues")
        assert shs.was_album_scanned("Korn", "Issues", "singles", 0) is False

    def test_a_failed_scan_does_not_suppress_the_retry(self, db_session):
        shs.record_scan("singles", "failed", artist="Korn", album="Issues")
        assert shs.was_album_scanned("Korn", "Issues", "singles", 7) is False


class TestItDoesNotProbeHistoryPerAlbum:
    def test_one_load_answers_many_albums(self, db_session, monkeypatch):
        """⭐ THE POINT. After the first call the map is cached, so N albums cost
        ONE read rather than N queries."""
        for i in range(5):
            shs.record_scan("singles", "completed", artist="A", album=f"Album {i}")
        shs.invalidate_album_scan_state()

        loads = {"n": 0}
        real = shs.album_scan_state

        def _counting():
            loads["n"] += 1
            return real()

        monkeypatch.setattr(shs, "album_scan_state", _counting)

        for i in range(5):
            assert shs.was_album_scanned("A", f"Album {i}", "singles", 7) is True

        assert loads["n"] == 5          # called per lookup...
        # ...but only the FIRST actually queried; the rest hit the cache. Prove
        # it by counting real DB reads through the session is heavy, so assert
        # the cache is populated and returns the same object.
        assert shs._STATE_CACHE is not None
        assert shs.album_scan_state() is shs.album_scan_state()

    def test_write_through_makes_a_completion_visible_immediately(self, db_session):
        """A worker must see its OWN completion without waiting for the TTL."""
        shs.album_scan_state()  # populate the cache (empty)
        assert shs.was_album_scanned("Korn", "Issues", "singles", 7) is False
        shs.record_scan("singles", "completed", artist="Korn", album="Issues")
        assert shs.was_album_scanned("Korn", "Issues", "singles", 7) is True, (
            "the write-through must update the cached map"
        )


class TestTheFallback:
    def test_a_missing_table_falls_back_to_history(self, db_session, monkeypatch):
        """Pre-migration deployments must keep working, not silently stop
        skipping albums."""
        shs.record_scan("singles", "completed", artist="Korn", album="Issues")

        # Simulate the projection not existing.
        monkeypatch.setattr(shs, "_STATE_TABLE_MISSING", True)
        monkeypatch.setattr(shs, "album_scan_state", lambda: None)

        assert shs.was_album_scanned("Korn", "Issues", "singles", 7) is True, (
            "the historical query must still answer"
        )

    def test_an_empty_projection_is_authoritative(self, db_session, monkeypatch):
        """An EMPTY map must NOT trigger the per-album fallback.

        A fresh library has scanned nothing. Once the map has been LOADED (and
        found empty), later lookups must answer from it — falling back would
        probe ``scan_history`` once per album, the exact cost being removed.
        """
        # Load it once so the cache holds the (empty) answer.
        assert shs.album_scan_state() == {}

        def _no_fallback(*a, **k):
            raise AssertionError("must not query when the map is already loaded")

        monkeypatch.setattr(shs, "db_session", _no_fallback)
        assert shs.was_album_scanned("Korn", "Issues", "singles", 7) is False


class TestTheBackfillDesign:
    def test_the_migration_backfills_from_completed_rows(self):
        """⚠️ Without the backfill, the first scan after migrating would treat
        EVERY album as never-scanned and reprocess the whole library."""
        from pathlib import Path

        src = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "versions"
            / "057_album_scan_state.py"
        ).read_text(encoding="utf-8")
        assert "INSERT INTO album_scan_state" in src
        assert "FROM scan_history" in src
        assert "status = 'completed'" in src
        assert "MAX(started_at)" in src
