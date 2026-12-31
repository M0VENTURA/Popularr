"""The scan WAITS for MusicBrainz to recover instead of parking the album.

Reported: a scan parked an album ("MusicBrainz unavailable — parked ...") when
the breaker opened mid-album, and the single-album scan finished with 0 tracks
processed. The requirement is that a scan always attempts to complete, even if
it has to wait, so ``_wait_for_musicbrainz`` now polls until the breaker closes
(or the scan is stopped/cancelled) instead of parking for a later retry.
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


def test_an_open_breaker_waits_until_it_closes_and_never_parks(monkeypatch):
    remaining = iter([30.0, 12.0, 12.0, 0.0])
    monkeypatch.setattr(
        mb, "circuit_remaining_seconds", lambda: next(remaining, 0.0)
    )
    slept: list[float] = []
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: slept.append(seconds))
    parked: list[tuple[str, str]] = []
    monkeypatch.setattr(
        runner,
        "_park_album_for_musicbrainz_retry",
        lambda artist, album, options=None, reason="": parked.append((artist, album))
        or {"queued": True},
    )

    assert runner._wait_for_musicbrainz(artist="A", album="B") is True

    assert parked == [], "the album must never be parked for a later retry"
    assert slept, "the scan must wait while the breaker is open"
    assert all(0 < seconds <= 30.0 for seconds in slept)


def test_the_wait_touches_the_scan_heartbeat(monkeypatch):
    remaining = iter([10.0, 0.0])
    monkeypatch.setattr(
        mb, "circuit_remaining_seconds", lambda: next(remaining, 0.0)
    )
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)
    touches: list[int] = []

    assert runner._wait_for_musicbrainz(
        artist="A",
        album="B",
        options={"_scan_activity": lambda: touches.append(1)},
    ) is True
    assert touches, "the wait must keep the stall watchdog from cancelling the scan"


def test_the_wait_shows_a_waiting_label_in_the_heartbeat_and_restores_it(monkeypatch):
    remaining = iter([10.0, 0.0])
    monkeypatch.setattr(
        mb, "circuit_remaining_seconds", lambda: next(remaining, 0.0)
    )
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)
    state: dict[str, object] = {"activity": "previous activity"}

    def _set(value):
        state["activity"] = value

    def _get():
        return state["activity"]

    assert runner._wait_for_musicbrainz(
        artist="A",
        album="B",
        options={
            "_scan_set_activity": _set,
            "_scan_get_activity": _get,
            "_scan_activity": lambda: None,
        },
    ) is True

    restored = state["activity"]
    assert restored == "previous activity", "the previous activity must be restored"


def test_the_wait_label_shows_the_breaker_remaining(monkeypatch):
    remaining = iter([10.0, 0.0])
    monkeypatch.setattr(
        mb, "circuit_remaining_seconds", lambda: next(remaining, 0.0)
    )
    seen: list[str] = []

    def _sleep(_seconds):
        activity = holder["activity"]
        if callable(activity):
            seen.append(str(activity()))

    monkeypatch.setattr(runner.time, "sleep", _sleep)
    holder: dict[str, object] = {}

    def _set(value):
        holder["activity"] = value

    assert runner._wait_for_musicbrainz(
        artist="A",
        album="B",
        options={
            "_scan_set_activity": _set,
            "_scan_get_activity": lambda: None,
            "_scan_activity": lambda: None,
        },
    ) is True

    assert seen and all(label.startswith("waiting for MusicBrainz") for label in seen)
    assert any("s remaining" in label for label in seen)


def test_a_long_wait_warns_once_past_the_configured_threshold(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock["t"])
    remaining = iter([10.0, 10.0, 0.0])
    monkeypatch.setattr(
        mb, "circuit_remaining_seconds", lambda: next(remaining, 0.0)
    )

    def _sleep(_seconds):
        clock["t"] += 3600.0

    monkeypatch.setattr(runner.time, "sleep", _sleep)
    monkeypatch.setattr(runner, "_provider_wait_max_seconds", lambda: 60.0)
    logged: list[str] = []
    monkeypatch.setattr(
        runner, "log_unified", lambda message, *a, **k: logged.append(str(message))
    )

    assert runner._wait_for_musicbrainz(artist="A", album="B") is True

    cap_lines = [
        line for line in logged if "provider_outage_max_wait_seconds" in line
    ]
    assert len(cap_lines) == 1, "the long outage is announced once, never aborts"
    assert "still waiting" in cap_lines[0]


def test_a_stopped_scan_leaves_the_pause(monkeypatch):
    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: 5.0)

    assert (
        runner._wait_for_musicbrainz(
            artist="A", album="B", should_stop=lambda: True
        )
        is False
    )


def test_a_stop_during_musicbrainz_wait_unwinds_the_scan():
    """A stop mid-album must take the stop unwind, not fall through to finalise.

    Previously every ``_wait_for_musicbrainz`` stop branch logged "Scan stopped
    while waiting for MusicBrainz" and ``break``-ed out of the album loop. That
    skipped ``finalise_scan`` bypass (still ran the whole-library Rating V2
    pass), reported the scan ``completed``, and summarised the run as "All
    albums were skipped". Each branch must return the stop unwind helper.
    """
    import inspect

    source = inspect.getsource(runner.run_scan)

    assert 'log_unified("Scan stopped while waiting for MusicBrainz")' not in source, (
        "a stopped scan must not be mislabelled as waiting on MusicBrainz"
    )
    assert "_abort_scan_for_stop(" in source
    assert source.count("return _abort_scan_for_stop(artist)") >= 8, (
        "every _wait_for_musicbrainz stop branch must use the unwind helper"
    )

    helper = source[source.index("def _abort_scan_for_stop"):]
    assert "finish(success=False)" in helper, (
        "the stop path must report the scan as stopped"
    )
    assert "outcome=\"cancelled\"" in helper, (
        "the unified scan event must not report completed"
    )


def test_artist_pipeline_does_not_report_complete_after_a_stop():
    import inspect

    from services.scanning import pipeline as scanning_pipeline

    source = inspect.getsource(scanning_pipeline._run_artist_scan_pipeline_inner)

    assert "_pop_result is False" in source, (
        "the artist pipeline must inspect the stopped result from the "
        "popularity pass instead of logging 'Artist scan complete'"
    )
    assert "Artist scan stopped" in source


def test_album_enrich_retry_keeps_retrying_instead_of_parking():
    """The retry loop must never park/raise — a scan always attempts to finish."""
    import inspect

    from services.popularity import scan_stage_runner as runner

    assert runner._ALBUM_ENRICH_MAX_ATTEMPTS >= 2
    source = inspect.getsource(runner.run_scan)
    retry_at = source.index("waiting and retrying the same album")
    window = source[retry_at: retry_at + 2500]
    assert "_ALBUM_ENRICH_MAX_ATTEMPTS" in window
    assert "_park_album_for_musicbrainz_retry(" not in window, (
        "an album must not be parked after repeated enrich attempts"
    )
    assert "raise _AlbumParkedForMusicBrainz(" not in window, (
        "an album must not be unwound/failed after repeated enrich attempts"
    )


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
