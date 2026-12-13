"""A database restart must PAUSE the Navidrome import, not fail it.

Reported: the dashboard's Navidrome Import row kept showing a red "Failed" after
PostgreSQL restarted. ``scan_artist_to_db`` raised ``DatabaseUnavailable``, the
orchestrator recorded the run as failed, and the badge stayed red for an
infrastructure problem that would clear in seconds.

``_import_artist_with_db_wait`` waits for the breaker and retries the artist. The
caller records a deferred/partial state if the cap is reached, never a plain
failure.
"""

from __future__ import annotations

import pytest

from db.engine import DatabaseUnavailable

from services.scanning.pipelines import navidrome_pipeline as np


def test_a_database_outage_is_retried(monkeypatch):
    calls = {"n": 0}

    def _scan():
        calls["n"] += 1
        if calls["n"] == 1:
            raise DatabaseUnavailable(2.0)
        return {"success": True}

    waits: list[dict] = []
    monkeypatch.setattr(
        np, "wait_for_db_available", lambda **kwargs: waits.append(kwargs) or True
    )
    monkeypatch.setattr(np, "is_stop_requested", lambda _file: False)

    result = np._import_artist_with_db_wait(
        _scan,
        artist_name="Artist",
        progress_file="progress.json",
        stop_flag=[False],
    )

    assert result == {"success": True}
    assert calls["n"] == 2, "the artist was not retried after the database returned"
    assert waits, "the import did not pause for the database breaker"


def test_a_stop_request_aborts_the_pause(monkeypatch):
    monkeypatch.setattr(np, "wait_for_db_available", lambda **kwargs: True)

    def _scan():
        raise DatabaseUnavailable(2.0)

    with pytest.raises(DatabaseUnavailable):
        np._import_artist_with_db_wait(
            _scan,
            artist_name="Artist",
            progress_file=None,
            stop_flag=[True],
        )


def test_the_wait_is_capped(monkeypatch):
    clock = {"now": 0.0}

    def _monotonic() -> float:
        clock["now"] += 1.0
        return clock["now"]

    monkeypatch.setattr(np.time, "monotonic", _monotonic)
    monkeypatch.setattr(np, "wait_for_db_available", lambda **kwargs: True)

    def _scan():
        raise DatabaseUnavailable(1.0)

    with pytest.raises(DatabaseUnavailable):
        np._import_artist_with_db_wait(
            _scan,
            artist_name="Artist",
            progress_file=None,
            stop_flag=None,
            max_wait_seconds=2.0,
        )
