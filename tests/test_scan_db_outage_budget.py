"""A stale outage timestamp must not abort a later, unrelated outage.

REPORTED (unified_scan.log)
---------------------------
PostgreSQL restarted at 18:20 and recovered at 18:31 after the scan's first
pause. The scan then ran healthily for five hours. When PostgreSQL restarted
again at 23:26, the full-scan loop still held the 18:20 timestamp and logged
``Database still unavailable after 18305s — aborting scan`` just ~90 seconds
into the new outage.

Also: ``the database system is not yet accepting connections`` must count as a
connection-level outage, and an inner popularity scan must retry on that raw
provider error rather than failing the artist.
"""

from __future__ import annotations

import contextlib
import types

import pytest

from db import engine as db_engine
from services.popularity import pipeline as pop_pipeline
from services.scanning.pipelines import popularity_pipeline as full_pipeline


def test_healthy_run_resets_the_outage_budget() -> None:
    # First outage at t=100; a retry ran from t=200 to t=18300 before failing.
    started, elapsed = full_pipeline._update_outage_budget(100.0, 200.0, 18300.0)
    assert started == 18300.0
    assert elapsed == 0.0


def test_immediate_retry_failure_keeps_the_original_outage_budget() -> None:
    started, elapsed = full_pipeline._update_outage_budget(100.0, 100.0, 105.0)
    assert started == 100.0
    assert elapsed == 5.0


def test_not_yet_accepting_connections_is_a_connection_outage() -> None:
    exc = RuntimeError(
        'connection to server failed: FATAL: the database system is not yet '
        'accepting connections'
    )
    assert db_engine._is_connection_level_db_error(exc) is True
    assert pop_pipeline._is_db_outage_error(exc) is True


def test_unrelated_error_is_not_treated_as_db_outage(monkeypatch) -> None:
    monkeypatch.setattr(db_engine, "reset_db_outage", db_engine.reset_db_outage)
    db_engine.reset_db_outage()
    assert pop_pipeline._is_db_outage_error(ValueError("bad metadata")) is False


def _run_with_scanner(monkeypatch, scanner_fn, pause_fn, clock):
    dummy = types.SimpleNamespace(__name__="dummy_scanner", run_scan=scanner_fn)
    monkeypatch.setattr(pop_pipeline, "_load_scanner_module", lambda: dummy)
    monkeypatch.setattr(pop_pipeline, "update", lambda **kwargs: None)
    monkeypatch.setattr(
        "helpers.logging_config.log_unified", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "services.popularity.scan_scope.global_playlists_deferred", lambda: True
    )
    monkeypatch.setattr(
        "services.popularity.progress_tracker.finish",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "services.scanning.scan_concurrency.scan_slot",
        lambda *_args, **_kwargs: contextlib.nullcontext(),
    )
    monkeypatch.setattr(pop_pipeline, "_pause_for_db_outage", pause_fn)
    monkeypatch.setattr(pop_pipeline.time, "monotonic", lambda: clock[0])
    return pop_pipeline.run_popularity_scan(artist_filter="Various Artists")


def test_raw_db_error_after_long_healthy_run_uses_a_fresh_budget(monkeypatch):
    clock = [0.0]
    pause_calls: list[float | None] = []
    scans = {"n": 0}

    def scanner(**_kwargs):
        scans["n"] += 1
        if scans["n"] == 1:
            clock[0] = 1000.0
            raise RuntimeError("server closed the connection unexpectedly")
        if scans["n"] == 2:
            # Five hours of healthy work since the previous retry started.
            clock[0] = 19000.0
            raise RuntimeError(
                "FATAL: the database system is not yet accepting connections"
            )
        return {"status": "complete", "tracks_processed": 1}

    def pause(_where, started_at):
        pause_calls.append(started_at)
        return started_at if started_at is not None else clock[0]

    result = _run_with_scanner(
        monkeypatch, scanner, pause, clock
    )
    assert result["status"] == "complete"
    assert pause_calls == [None, None], (
        "the second, unrelated outage must start a fresh 600s budget"
    )


def test_exhausted_outage_budget_raises_database_unavailable(monkeypatch):
    clock = [0.0]
    scans = {"n": 0}

    def scanner(**_kwargs):
        scans["n"] += 1
        clock[0] += 1.0
        raise RuntimeError("server closed the connection unexpectedly")

    def pause(_where, _started_at):
        return None

    with pytest.raises(db_engine.DatabaseUnavailable):
        _run_with_scanner(monkeypatch, scanner, pause, clock)
