"""MusicBrainz API rules: Retry-After honouring and no wasted fallback calls.

MusicBrainz's rate-limiting rules say a 503 with a ``Retry-After`` header asks
the client to WAIT that many seconds, and that over the 1 req/s budget the IP
is declined (503) until the rate drops. Two gaps were fixed:

* a 503's ``Retry-After`` was only honoured when the failure also tripped the
  circuit breaker — a sub-threshold 503 was followed up at the normal pace;
* a UI release search whose primary query FAILED (503/timeout) still ran both
  fallback queries, making the modal sit on "responding slowly" and time out.
"""

from __future__ import annotations

import time

import httpx

import api_clients.musicbrainz_http as mb


class _RetryAfterStub:
    def __init__(self) -> None:
        self.deferred: list[float] = []

    def defer_musicbrainz(self, seconds: float) -> float:
        self.deferred.append(float(seconds))
        return float(seconds)


def _reset_mb(monkeypatch, tmp_path):
    import services.musicbrainz_priority as mp

    monkeypatch.setenv(mp.BREAKER_FILE_ENV, str(tmp_path / "musicbrainz_breaker.json"))
    monkeypatch.setattr(mb, "_scheduled_turn", lambda *a, **k: __import__("contextlib").nullcontext())
    monkeypatch.setattr(mb, "_strict_throttle", lambda: None)
    monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", 0.0)
    monkeypatch.setattr(mb, "_CIRCUIT_LEVEL", 0)
    monkeypatch.setattr(mb, "_HTTP_FAILURES", 0)
    monkeypatch.setattr(mb, "_TRANSPORT_FAILURES", 0)
    monkeypatch.setattr(mb, "_HTTP_FAILURE_EVENTS", [])
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_EPOCH", 0.0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_AT", 0.0)
    mb._ETAG_CACHE.clear()
    mb._NOT_FOUND_CACHE.clear()


def test_retry_after_on_a_sub_threshold_503_defers_the_shared_slot(monkeypatch, tmp_path):
    """One 503 with Retry-After must hold the next request back — no breaker trip needed."""
    _reset_mb(monkeypatch, tmp_path)
    stub = _RetryAfterStub()
    monkeypatch.setattr(mb, "_rate_limiter", stub)

    class _Session:
        def get(self, url, **_kwargs):
            request = httpx.Request("GET", url)
            return httpx.Response(
                503, headers={"Retry-After": "7"}, request=request
            )

    client = mb.MusicBrainzHttpClient(http_session=_Session())
    payload = client.get("release-group/", params={"query": 'artist:"X"', "fmt": "json"})

    assert payload == {}
    assert stub.deferred == [7.0], "the 503 Retry-After was not handed to the shared limiter"
    assert mb._breaker_open() is False, "a single 503 must not trip the breaker"


def test_defer_musicbrainz_pushes_the_next_slot(tmp_path):
    from services.infrastructure.api_rate_limiter import APIRateLimiter

    limiter = APIRateLimiter(state_file=str(tmp_path / "api_state.json"))
    deferred = limiter.defer_musicbrainz(5.0)
    assert 4.0 <= deferred <= 5.5

    wait = limiter._reserve_shared_slot(
        "musicbrainz", 1.0, "musicbrainz_daily_count"
    )
    assert wait >= 4.0, "the shared slot must still wait out the deferred Retry-After"
    assert time.monotonic()  # keep the import used


async def test_a_failed_search_query_does_not_run_the_fallbacks(client, monkeypatch):
    """A 503/timeout is not "no results": the alternates would only add latency."""
    from routes import musicbrainz_routes as mr

    calls: list[tuple[str, dict]] = []

    class _FakeClient:
        def is_available(self):
            return True

        def get(self, endpoint, *, params=None, timeout=None):
            calls.append((endpoint, dict(params or {})))
            return {}

        def search_artists(self, *args, **kwargs):
            calls.append(("artist/", {}))
            return []

    monkeypatch.setattr(mr, "_get_mb_client", lambda: _FakeClient())

    resp = await client.post(
        "/api/musicbrainz/search",
        json={"artist": "Inner Shrine", "album": "The Last Day on Earth"},
    )
    assert resp.status_code == 200
    data = await resp.get_json()

    assert len(calls) == 1, (
        "the two fallback queries ran after the primary query FAILED — one "
        "search turns into three slow MusicBrainz calls"
    )
    assert data.get("degraded") is True
