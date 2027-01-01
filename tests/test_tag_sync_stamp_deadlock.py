"""The file-tag sync stamp must not deadlock against the album's other writers.

Reported (PostgreSQL, during an Ad Infinitum — Abyss scan)::

    WARNING album_tag_sync_service File-tag sync stamp failed album='Abyss'
    error='deadlock detected ... Process 4723 waits for ShareLock on
    transaction 6711514; blocked by process 4699 ... CONTEXT: while updating
    tuple (3810,7) in relation "tracks"
    UPDATE tracks SET file_tags_synced_at = CURRENT_TIMESTAMP
    WHERE CAST(id AS TEXT) IN (11 ids)'

The stamp used ONE multi-row UPDATE, which takes its row locks in scan order and
interleaves with the other writers of the same album. It now issues one UPDATE
per track in SORTED id order (the same fix as ``mark_local_tags_written_for_track_ids``)
and retries a deadlock instead of giving up on the stamp.
"""

from __future__ import annotations

from db import engine as db_engine
from services.metadata import album_tag_sync_service as svc


class _RecordingSession:
    def __init__(self, log, *, fail_first: bool = False, error: Exception | None = None):
        self.log = log
        self.fail_first = fail_first
        self.error = error
        self._failed = False

    def execute(self, sql, params=None):
        if self.error is not None:
            raise self.error
        if self.fail_first and not self._failed:
            self._failed = True
            raise RuntimeError("deadlock detected")
        self.log.append((str(sql), dict(params or {})))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_the_stamp_is_one_row_per_statement_in_sorted_id_order(monkeypatch):
    log: list = []
    monkeypatch.setattr(db_engine, "db_session", lambda *a, **k: _RecordingSession(log))

    svc._stamp_tag_sync("Ad Infinitum", "Abyss", ["zzz", "aaa", "mmm"])

    assert [p["track_id"] for _, p in log] == ["aaa", "mmm", "zzz"]
    for sql, _ in log:
        assert "IN (" not in sql
        assert ":track_id" in sql


def test_a_deadlock_is_retried_not_logged_as_a_failed_stamp(monkeypatch):
    log: list = []
    sessions = {"n": 0}

    def _session(*a, **k):
        sessions["n"] += 1
        return _RecordingSession(log, fail_first=sessions["n"] == 1)

    monkeypatch.setattr(db_engine, "db_session", _session)

    svc._stamp_tag_sync("Ad Infinitum", "Abyss", ["b", "a"])

    assert [p["track_id"] for _, p in log] == ["a", "b"]
    assert sessions["n"] == 2


def test_a_plain_failure_is_still_swallowed(monkeypatch):
    """CONTROL — only a deadlock is retried; a real error must not loop."""
    log: list = []
    sessions = {"n": 0}

    def _session(*a, **k):
        sessions["n"] += 1
        return _RecordingSession(log, error=RuntimeError("connection closed"))

    monkeypatch.setattr(db_engine, "db_session", _session)

    svc._stamp_tag_sync("Ad Infinitum", "Abyss", ["a"])

    assert sessions["n"] == 1
    assert log == []
