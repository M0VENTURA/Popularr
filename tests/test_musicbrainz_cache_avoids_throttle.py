"""A repeated MusicBrainz lookup must not cost a throttle slot every time.

⭐⭐ THE FINDING.

MusicBrainz allows 1 request/second and the limiter enforces it ACROSS PROCESSES
(``services/infrastructure/api_rate_limiter``). With 4 hypercorn workers plus the
queue worker sharing that budget, the whole deployment gets 3,600 requests an
hour — so every request that does not need to happen is real time returned.

The client already had a conditional-GET layer (``If-None-Match``), which saves
BANDWIDTH. It did not save the two costs that actually bound a scan:

  * a request, which must claim the shared throttle slot, and
  * a round trip that can sit through ``read_timeout``.

And a scan re-reads the SAME releases repeatedly — the album-type search, the
release fetch, the comparison and the missing-track pass all resolve the same
MBIDs. Each of those was spending a slot to be told "unchanged" by a 304.

⚠️ THE CACHE ALSO HAD NO CONCEPT OF AGE. ``_ETAG_CACHE`` stored
``[etag, payload]`` with no timestamp and evicted purely by LRU count, so a
payload could be revalidated over the network indefinitely.

Now a payload confirmed within ``_ETAG_SERVE_WITHOUT_REVALIDATING_SECONDS`` is
returned immediately — no request, no throttle — and a 304 refreshes that stamp.
Outside the window the original revalidate-and-refresh behaviour resumes, so a
genuinely edited release is still picked up.
"""

from __future__ import annotations

import time

import pytest

import api_clients.musicbrainz_http as mbh


class _FakeResponse:
    status_code = 200

    def __init__(self, payload: dict | None = None):
        self._payload = payload or {"id": "rel-1", "title": "Album"}
        self.url = type("U", (), {"path": "/ws/2/release/x"})()

    headers = {"etag": '"abc123"'}

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._payload


class _FakeSession:
    def __init__(self) -> None:
        self.calls = 0

    def get(self, *_a, **_k):
        self.calls += 1
        return _FakeResponse()


@pytest.fixture()
def client(monkeypatch):
    """A client whose throttle and session are both counted, never real."""
    monkeypatch.setattr(mbh, "_strict_throttle", lambda: throttles.append(1))
    session = _FakeSession()
    c = mbh.MusicBrainzHttpClient(http_session=session)
    mbh._ETAG_CACHE.clear()
    yield c, session, throttles
    mbh._ETAG_CACHE.clear()


#: Shared counter so the fixture's lambda can append to it.
throttles: list[int] = []


@pytest.fixture(autouse=True)
def _reset_counter():
    throttles.clear()
    yield
    throttles.clear()


ENDPOINT = "release/aaa-111"
PARAMS = {"inc": "media"}


class TestRepeatsAreFree:
    def test_identical_lookups_hit_the_network_once(self, client) -> None:
        """⭐ THE FIX: five lookups, one request."""
        c, session, throttle_calls = client

        for _ in range(5):
            c.get(ENDPOINT, params=PARAMS)

        assert session.calls == 1, (
            f"5 identical lookups made {session.calls} requests; the repeated "
            f"reads a scan performs should cost nothing"
        )

    def test_identical_lookups_spend_one_throttle_slot(self, client) -> None:
        """⚠️ THE THROTTLE IS THE SCARCE RESOURCE, not bandwidth.

        1 req/s shared across 5 processes is 3,600/hour for the whole
        deployment, so a slot spent revalidating an unchanged payload is time the
        scan never gets back.
        """
        c, _session, throttle_calls = client

        for _ in range(5):
            c.get(ENDPOINT, params=PARAMS)

        assert len(throttle_calls) == 1

    def test_the_payload_is_returned_correctly_from_cache(self, client) -> None:
        """CONTROL: serving from cache must not corrupt the result."""
        c, _session, _t = client

        first = c.get(ENDPOINT, params=PARAMS)
        second = c.get(ENDPOINT, params=PARAMS)

        assert first == second == {"id": "rel-1", "title": "Album"}


class TestTheCacheIsStillCorrect:
    def test_a_different_query_goes_to_the_network(self, client) -> None:
        """CONTROL — the key covers the full param set."""
        c, session, _t = client

        c.get(ENDPOINT, params={"inc": "media"})
        c.get(ENDPOINT, params={"inc": "labels"})

        assert session.calls == 2, "a different inc must not reuse the payload"

    def test_a_different_endpoint_goes_to_the_network(self, client) -> None:
        c, session, _t = client

        c.get("release/aaa", params=PARAMS)
        c.get("release/bbb", params=PARAMS)

        assert session.calls == 2

    def test_an_expired_entry_revalidates(self, client, monkeypatch) -> None:
        """⭐ STALENESS STILL WORKS — this is not a permanent cache."""
        c, session, _t = client
        monkeypatch.setattr(
            mbh.MusicBrainzHttpClient,
            "_ETAG_SERVE_WITHOUT_REVALIDATING_SECONDS",
            0.01,
        )

        c.get(ENDPOINT, params=PARAMS)
        time.sleep(0.05)
        c.get(ENDPOINT, params=PARAMS)

        assert session.calls == 2, "a stale entry must be revalidated"

    def test_clear_caches_drops_the_entries(self, client) -> None:
        """CONTROL — the public escape hatch must still work."""
        c, session, _t = client

        c.get(ENDPOINT, params=PARAMS)
        c.clear_caches()
        c.get(ENDPOINT, params=PARAMS)

        assert session.calls == 2

    def test_a_fresh_cache_hit_never_enters_the_queue(self, client, monkeypatch) -> None:
        """A cache hit must not wait behind the single MusicBrainz queue slot."""
        import services.enrichment.musicbrainz_request_dispatcher as mq

        c, session, _t = client
        key = mbh._etag_cache_key(ENDPOINT, {**PARAMS, "fmt": "json"})
        mbh._ETAG_CACHE.set(key, ['"e"', {"cached": True}, time.monotonic()])
        monkeypatch.setattr(mq, "queue_available", lambda: True)
        submitted: list = []
        monkeypatch.setattr(
            mq,
            "submit_and_wait",
            lambda *a, **k: submitted.append(1) or {"wrong": True},
        )

        result = c.get(ENDPOINT, params=PARAMS)

        assert result == {"cached": True}
        assert submitted == [], "a fresh cache hit was enqueued behind the queue"
        assert session.calls == 0


class TestTheWindowIsSane:
    def test_it_is_long_enough_to_collapse_one_scan(self) -> None:
        """A scan's album-level passes all fall inside one window."""
        assert mbh.MusicBrainzHttpClient._ETAG_SERVE_WITHOUT_REVALIDATING_SECONDS >= 600

    def test_it_is_short_enough_to_pick_up_an_edit(self) -> None:
        """⚠️ TOO LONG WOULD HIDE A CORRECTED RELEASE ACROSS SCANS."""
        assert mbh.MusicBrainzHttpClient._ETAG_SERVE_WITHOUT_REVALIDATING_SECONDS <= 24 * 3600

    def test_a_legacy_two_element_entry_still_works(self, client) -> None:
        """An entry written before the timestamp existed must not break."""
        c, session, _t = client
        key = mbh._etag_cache_key(ENDPOINT, PARAMS)
        # A 2-tuple: no cached_at, so it can only be REVALIDATED, never served
        # blindly. That is the safe reading of "I do not know how old this is".
        mbh._ETAG_CACHE.set(key, ['"abc123"', {"id": "rel-1", "title": "Album"}])

        result = c.get(ENDPOINT, params=PARAMS)

        assert result == {"id": "rel-1", "title": "Album"}
        assert session.calls == 1, "an undated entry must still be revalidated"
