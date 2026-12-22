"""A breaker must delay MusicBrainz requests, never drop their data."""

from __future__ import annotations

import time

import httpx

import api_clients.musicbrainz_http as mb


def _response(url: str, payload: dict) -> httpx.Response:
    request = httpx.Request("GET", url)
    return httpx.Response(200, json=payload, headers={"etag": ""}, request=request)


def test_a_background_request_waits_until_the_breaker_closes(monkeypatch):
    monkeypatch.setattr(mb, "_strict_throttle", lambda: None)
    monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", time.monotonic() + 60)
    monkeypatch.setattr(mb, "_TRANSPORT_FAILURES", 0)
    monkeypatch.setattr(mb, "_FG_WAITING", 0)
    monkeypatch.setattr(mb, "_FG_ACTIVE", 0)
    monkeypatch.setattr(mb, "_BG_INFLIGHT", 0)
    mb._ETAG_CACHE.clear()

    sleeps = {"n": 0}

    def _fake_sleep(seconds):
        sleeps["n"] += 1
        # Close the breaker on the first wait — the request must then proceed.
        monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", 0.0)

    monkeypatch.setattr(mb.time, "sleep", _fake_sleep)

    class _Session:
        def get(self, url, **_kwargs):
            return _response(url, {"ok": True})

    mb.reset_thread_circuit_drop_count()
    drops_before = mb.circuit_drop_count()
    client = mb.MusicBrainzHttpClient(http_session=_Session())

    payload = client.get("recording/delayed-request")

    assert payload == {"ok": True}
    assert sleeps["n"] >= 1, "the breaker-open request was not delayed"
    assert mb.circuit_drop_count() == drops_before, "a breaker must never drop data"
    assert mb.thread_circuit_drop_count() == 0
    assert mb._CIRCUIT_OPEN_UNTIL == 0.0


def test_a_reset_starts_a_fresh_track_count():
    mb._THREAD_DROP_COUNT.count = 4

    mb.reset_thread_circuit_drop_count()

    assert mb.thread_circuit_drop_count() == 0
