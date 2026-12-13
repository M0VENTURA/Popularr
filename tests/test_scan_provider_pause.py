"""The scan pauses while the MusicBrainz breaker is open.

Reported: a targeted album scan walked every track during a 503 outage, dropping
each MusicBrainz search ("not recording a miss" for 20 tracks). The user wants
the scan to PAUSE and then continue, because a scan completing fully matters
more than raw speed.

``_wait_for_musicbrainz`` is that pause. It must:
  * sleep until the breaker closes,
  * keep the heartbeat alive so the stall watchdog does not cancel the artist,
  * stop promptly when the user cancels, and
  * still give up after a very long outage (then the album is retried later).
"""

from __future__ import annotations

import api_clients.musicbrainz_http as mb

from services.popularity import scan_stage_runner as runner


def test_it_sleeps_until_the_breaker_closes(monkeypatch):
    remaining = iter([2.0, 1.0, 0.0])
    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: next(remaining))
    slept: list[float] = []
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: slept.append(seconds))

    assert runner._wait_for_musicbrainz(artist="A", album="B") is True
    assert slept, "the scan did not pause while the breaker was open"
    assert sum(slept) >= 2.0


def test_it_returns_immediately_when_the_breaker_is_closed(monkeypatch):
    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: 0.0)
    slept: list[float] = []
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: slept.append(seconds))

    assert runner._wait_for_musicbrainz(artist="A", album="B") is True
    assert slept == []


def test_a_stopped_scan_leaves_the_pause(monkeypatch):
    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: 5.0)
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)

    assert (
        runner._wait_for_musicbrainz(
            artist="A", album="B", should_stop=lambda: True
        )
        is False
    )


def test_a_very_long_outage_is_capped(monkeypatch):
    """After the cap the scan proceeds and the album is retried next run."""
    clock = {"now": 0.0}

    def _monotonic() -> float:
        clock["now"] += 0.1
        return clock["now"]

    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: 999.0)
    monkeypatch.setattr(runner.time, "monotonic", _monotonic)
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(runner, "_provider_wait_max_seconds", lambda: 0.05)

    assert runner._wait_for_musicbrainz(artist="A", album="B") is True
