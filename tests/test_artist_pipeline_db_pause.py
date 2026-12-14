"""A database restart must DEFER a targeted artist scan, not fail it.

Reported: ``❌ Artist scan failed for Various Artists`` / ``Artist pipeline
crashed`` after PostgreSQL restarted, followed by a red Failed badge for a run
that should simply retry. The full-library loop already paused and retried this
artist; the targeted path did not.
"""

from __future__ import annotations

import contextlib
import types

import pytest

from db.engine import DatabaseUnavailable

from services.scanning.pipelines import artist_pipeline as ap


def _patch_db(monkeypatch, *, outage: bool, wait: bool):
    waits: list[dict] = []
    monkeypatch.setattr("db.engine.is_db_outage_active", lambda: outage)
    monkeypatch.setattr(
        "db.engine.wait_for_db_available",
        lambda **kwargs: waits.append(kwargs) or wait,
    )
    return waits


def test_targeted_artist_scan_retries_after_db_outage(monkeypatch):
    calls: list[str] = []

    def _run(artist, **kwargs):
        calls.append(artist)
        if len(calls) == 1:
            raise DatabaseUnavailable(1.0)

    monkeypatch.setattr(
        "services.scanning.pipeline.run_artist_scan_pipeline", _run
    )
    waits = _patch_db(monkeypatch, outage=False, wait=True)

    ap.run_artist_pipeline("Artist")

    assert calls == ["Artist", "Artist"], "the artist was not retried"
    assert waits, "the targeted scan did not pause for the database breaker"


def test_targeted_artist_scan_defers_when_the_wait_cap_is_reached(monkeypatch):
    def _run(*args, **kwargs):
        raise DatabaseUnavailable(1.0)

    monkeypatch.setattr(
        "services.scanning.pipeline.run_artist_scan_pipeline", _run
    )
    _patch_db(monkeypatch, outage=False, wait=False)

    recorded: list[tuple] = []
    monkeypatch.setattr(
        "services.scanning.scan_history_service.record_scan",
        lambda *args, **kwargs: recorded.append((args, kwargs)),
    )
    monkeypatch.setattr(
        "services.scanning.scan_state.write_progress_with_current_artist",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "services.scanning.scan_state.get_scan_progress_path",
        lambda *args, **kwargs: "popularity_scan.json",
    )

    ap.run_artist_pipeline("Artist")  # must NOT raise

    assert any(
        args[:2] == ("artist", "deferred")
        for args, _kwargs in recorded
    ), f"a database outage was not recorded as deferred: {recorded}"


def test_popularity_pipeline_marks_progress_deferred_on_db_outage(monkeypatch):
    from services.popularity import pipeline as pp

    def _scan(**kwargs):
        raise DatabaseUnavailable(1.0)

    scanner = types.SimpleNamespace(__name__="fake_scanner", run_scan=_scan)
    monkeypatch.setattr(pp, "_load_scanner_module", lambda: scanner)
    monkeypatch.setattr(pp, "_reload_config_before_scan", lambda: None)
    monkeypatch.setattr(pp, "_log_scan_config", lambda: None)
    monkeypatch.setattr(pp, "clear_stop_request", lambda *a, **k: None)
    monkeypatch.setattr(
        "services.scanning.scan_concurrency.scan_slot",
        lambda *a, **k: contextlib.nullcontext(),
    )

    writes: list[dict] = []
    monkeypatch.setattr(
        pp,
        "write_progress_with_current_artist",
        lambda *args, **kwargs: writes.append(kwargs.get("extra") or {}),
    )

    with pytest.raises(DatabaseUnavailable):
        pp.run_popularity_scan(progress_file="popularity_scan")

    assert any(extra.get("status") == "deferred" for extra in writes), writes


def test_a_popularity_scan_resumes_after_the_database_recovers(monkeypatch):
    """The popularity/singles wrapper used to defer instead of resuming."""
    from services.popularity import pipeline as pp

    calls: list[dict] = []

    def _scan(**kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise DatabaseUnavailable(1.0)
        return {"tracks_processed": 1}

    scanner = types.SimpleNamespace(__name__="fake_scanner", run_scan=_scan)
    monkeypatch.setattr(pp, "_load_scanner_module", lambda: scanner)
    monkeypatch.setattr(pp, "_reload_config_before_scan", lambda: None)
    monkeypatch.setattr(pp, "_log_scan_config", lambda: None)
    monkeypatch.setattr(pp, "clear_stop_request", lambda *a, **k: None)
    monkeypatch.setattr(pp, "_resume_artist_from_checkpoint", lambda _p: "Artist B")
    monkeypatch.setattr(
        "db.engine.is_db_outage_active", lambda: True
    )
    monkeypatch.setattr(
        "db.engine.wait_for_db_available", lambda **kwargs: True
    )
    monkeypatch.setattr(
        "services.scanning.scan_concurrency.scan_slot",
        lambda *a, **k: contextlib.nullcontext(),
    )
    monkeypatch.setattr(pp, "refresh_curated_playlists", lambda **k: None, raising=False)
    monkeypatch.setattr(pp, "write_progress_with_current_artist", lambda *a, **k: None)

    result = pp.run_popularity_scan(progress_file="popularity_scan")

    assert result == {"tracks_processed": 1}
    assert len(calls) == 2, calls
    assert calls[1].get("resume_from") == "Artist B"
