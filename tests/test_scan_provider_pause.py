"""The scan parks an album instead of sleeping while the MusicBrainz breaker is open.

Reported: a scan spent hours in ``_wait_for_musicbrainz`` while the breaker was
open, holding the whole runner on one album. The album is now persisted to the
durable retry queue and the scan moves on.
"""

from __future__ import annotations

import pytest

import api_clients.musicbrainz_http as mb

from services.popularity import scan_stage_runner as runner


def test_it_returns_immediately_when_the_breaker_is_closed(monkeypatch):
    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: 0.0)
    slept: list[float] = []
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: slept.append(seconds))

    assert runner._wait_for_musicbrainz(artist="A", album="B") is True
    assert slept == []


def test_an_open_breaker_parks_the_album_and_does_not_sleep(monkeypatch):
    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: 30.0)
    slept: list[float] = []
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: slept.append(seconds))
    parked: list[tuple[str, str]] = []
    monkeypatch.setattr(
        runner,
        "_park_album_for_musicbrainz_retry",
        lambda artist, album, options=None, reason="": parked.append((artist, album))
        or {"queued": True},
    )

    with pytest.raises(runner._AlbumParkedForMusicBrainz):
        runner._wait_for_musicbrainz(artist="A", album="B")

    assert parked == [("A", "B")]
    assert slept == [], "the scan must not sleep on the breaker"


def test_a_stopped_scan_leaves_the_pause(monkeypatch):
    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: 5.0)

    assert (
        runner._wait_for_musicbrainz(
            artist="A", album="B", should_stop=lambda: True
        )
        is False
    )


def test_album_enrich_retries_are_bounded_and_parked():
    """Repeated 120s timeouts must not hold the scan on one album forever."""
    import inspect

    from services.popularity import scan_stage_runner as runner

    assert runner._ALBUM_ENRICH_MAX_ATTEMPTS >= 2
    source = inspect.getsource(runner.run_scan)
    retry_at = source.index("waiting and retrying the same album")
    window = source[retry_at: retry_at + 2500]
    assert "_ALBUM_ENRICH_MAX_ATTEMPTS" in window
    assert "_park_album_for_musicbrainz_retry(" in window
    assert "raise _AlbumParkedForMusicBrainz(" in window


def test_parking_uses_the_durable_retry_queue(monkeypatch):
    captured: dict = {}

    def _fake_enqueue(job_type, payload, **kwargs):
        captured.update(
            job_type=job_type,
            payload=payload,
            retry_key=kwargs.get("retry_key"),
        )
        return {"queued": True}

    monkeypatch.setattr(
        "services.enrichment.musicbrainz_retry_queue.enqueue_musicbrainz_retry",
        _fake_enqueue,
    )

    result = runner._park_album_for_musicbrainz_retry(
        "Artist",
        "Album",
        {"force": True, "metadata_only": False},
        "breaker open",
    )

    assert result["queued"] is True
    assert captured["job_type"] == "scan_album"
    assert captured["payload"]["artist"] == "Artist"
    assert captured["payload"]["album"] == "Album"
    assert captured["payload"]["force"] is True
    assert captured["retry_key"] == "scan_album|artist|album"
