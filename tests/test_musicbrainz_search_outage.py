"""The release modal must not present a partial list as a complete answer.

Reported: searching "American Pie" showed 1 result, a refresh showed 2. The
endpoint merges a local cache with several MusicBrainz fallbacks, and a request
dropped by an open circuit breaker returns ``[]`` without raising — so an outage
produced a different subset each time.

The route now KEEPS the search running against the local cache, returns those
results with ``degraded: true`` and a "search is slowed" warning, and never lets
a dropped MusicBrainz request masquerade as a genuine small result set. The modal
renders the cached results with the warning and a Retry button.
"""

from __future__ import annotations


class _UnavailableMB:
    def is_available(self) -> bool:
        return False

    def get(self, *_args, **_kwargs):
        return {}


async def test_the_release_modal_keeps_cached_results_and_reports_a_slow_search(
    client, monkeypatch
):
    from routes import musicbrainz_routes as mr

    monkeypatch.setattr(mr, "_get_mb_client", lambda: _UnavailableMB())

    resp = await client.post(
        "/api/musicbrainz/search",
        json={"artist": "Various Artists", "album": "American Pie"},
    )

    assert resp.status_code == 200
    data = await resp.get_json()
    assert data["success"] is True
    assert data["degraded"] is True
    warning = data["warning"].lower()
    assert "slowed" in warning and "circuit breaker" in warning
    assert data["retry_after_seconds"] == 60
    # The local cache is still searched; in this test DB it is empty, but the
    # response must never be a bare "no results" without the degradation flag.
    assert isinstance(data["releases"], list)


async def test_a_provider_answered_search_is_not_marked_cached_only(
    client, monkeypatch
):
    from routes import musicbrainz_routes as mr

    class _AnsweringButUnavailableBreaker:
        def is_available(self) -> bool:
            return False

        def get(self, *_args, **_kwargs):
            return {"release-groups": [], "count": 0}

    monkeypatch.setattr(mr, "_get_mb_client", lambda: _AnsweringButUnavailableBreaker())

    resp = await client.post(
        "/api/musicbrainz/search",
        json={"artist": "Ether Realm", "album": "Season Of Bloodshed"},
    )

    assert resp.status_code == 200
    data = await resp.get_json()
    assert data["success"] is True
    assert not data.get("degraded"), (
        "a search the provider actually answered must not show the stale breaker banner"
    )
    assert "warning" not in data
    assert data["releases"] == []
