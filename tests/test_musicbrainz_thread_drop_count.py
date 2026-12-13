"""A breaker drop is attributed to the thread/track that hit it."""

from __future__ import annotations

import time

import api_clients.musicbrainz_http as mb


def test_a_breaker_drop_increments_the_thread_count(monkeypatch):
    monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", time.monotonic() + 60)
    mb.reset_thread_circuit_drop_count()

    client = mb.MusicBrainzHttpClient()
    client.get("/recording/thread-drop-test")

    assert mb.thread_circuit_drop_count() == 1
    assert mb.circuit_drop_count() >= 1


def test_a_reset_starts_a_fresh_track_count():
    mb._THREAD_DROP_COUNT.count = 4

    mb.reset_thread_circuit_drop_count()

    assert mb.thread_circuit_drop_count() == 0
