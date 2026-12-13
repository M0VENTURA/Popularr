"""The album-page MusicBrainz proposal must not hang the worker or the page.

Reported: "Could not load MusicBrainz metadata: Request timed out after 30s" on
Lookup MBID while MusicBrainz was returning 503s.

Two causes:

* the proposal ran INLINE on the Quart event loop, so a slow/503-ing provider
  froze every request in that worker, and
* there was no deadline, so the browser's 30s fetch timeout fired first and the
  page showed a bare client-side error.

The fix offloads the work to a thread with a deadline below 30s, and fails fast
when the provider's circuit breaker is already open.
"""

from __future__ import annotations

import time

from routes import album_routes as ar

BODY = {"artist": "Artist", "album": "Album", "release_mbid": "rel-1"}


class _UnavailableMB:
    def is_available(self) -> bool:
        return False


class _AvailableMB:
    def is_available(self) -> bool:
        return True


async def test_proposal_fails_fast_when_the_breaker_is_open(client, monkeypatch):
    monkeypatch.setattr(
        "services.enrichment.musicbrainz_service.get_shared_mb_client",
        lambda: _UnavailableMB(),
    )

    resp = await client.post("/api/album/musicbrainz/propose", json=BODY)

    assert resp.status_code == 503
    data = await resp.get_json()
    assert data["success"] is False
    assert "unavailable" in data["error"].lower()


async def test_proposal_returns_a_deadline_error_instead_of_hanging(client, monkeypatch):
    monkeypatch.setattr(
        "services.enrichment.musicbrainz_service.get_shared_mb_client",
        lambda: _AvailableMB(),
    )
    # Shrink the deadline so the test does not wait 20s.
    monkeypatch.setattr(ar, "_MB_LOOKUP_DEADLINE_SECONDS", 0.05)

    def _slow_proposal(*_args, **_kwargs):
        time.sleep(0.3)
        return {"success": True}

    monkeypatch.setattr(
        "services.metadata.metadata_proposal_service.propose_album_metadata",
        _slow_proposal,
    )

    started = time.monotonic()
    resp = await client.post("/api/album/musicbrainz/propose", json=BODY)
    elapsed = time.monotonic() - started

    assert resp.status_code == 504
    data = await resp.get_json()
    assert data["success"] is False
    assert "took too long" in data["error"].lower()
    assert elapsed < 5, "the handler waited for the slow provider instead of its deadline"


# ---------------------------------------------------------------------------
# The other album-page MusicBrainz calls fail fast on an open breaker too.
# ---------------------------------------------------------------------------


async def test_album_lookup_fails_fast_when_the_breaker_is_open(client, monkeypatch):
    monkeypatch.setattr(
        "services.enrichment.musicbrainz_service.get_shared_mb_client",
        lambda: _UnavailableMB(),
    )
    resp = await client.post(
        "/api/album/musicbrainz", json={"artist": "Artist", "album": "Album"}
    )
    assert resp.status_code == 503
    data = await resp.get_json()
    assert data["success"] is False
    assert "unavailable" in data["error"].lower()


async def test_compare_fails_fast_when_the_breaker_is_open(client, monkeypatch):
    monkeypatch.setattr(
        "services.enrichment.musicbrainz_service.get_shared_mb_client",
        lambda: _UnavailableMB(),
    )
    resp = await client.post(
        "/api/album/musicbrainz/compare",
        json={"release_group_mbid": "rg-1", "artist": "Artist", "album": "Album"},
    )
    assert resp.status_code == 503
    data = await resp.get_json()
    assert data["success"] is False


async def test_release_group_browse_fails_fast_when_the_breaker_is_open(client, monkeypatch):
    monkeypatch.setattr(
        "services.enrichment.musicbrainz_service.get_shared_mb_client",
        lambda: _UnavailableMB(),
    )
    resp = await client.post(
        "/api/album/musicbrainz/release-group/releases",
        json={"release_group_mbid": "rg-1"},
    )
    assert resp.status_code == 503
    data = await resp.get_json()
    assert data["success"] is False
