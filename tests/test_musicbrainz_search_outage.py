"""The release modal must not present a partial list as a complete answer.

Reported: searching "American Pie" showed 1 result, a refresh showed 2. The
endpoint merges a local cache with several MusicBrainz fallbacks, and a request
dropped by an open circuit breaker returns ``[]`` without raising — so an outage
produced a different subset each time.

The route now fails fast with a clear error when the breaker is open (and when a
request is dropped mid-search), so the modal says "MusicBrainz is unavailable"
instead of showing a smaller list that looks authoritative.
"""

from __future__ import annotations


class _UnavailableMB:
    def is_available(self) -> bool:
        return False


async def test_the_release_modal_reports_an_outage_instead_of_a_partial_list(
    client, monkeypatch
):
    from routes import musicbrainz_routes as mr

    monkeypatch.setattr(mr, "_get_mb_client", lambda: _UnavailableMB())

    resp = await client.post(
        "/api/musicbrainz/search",
        json={"artist": "Various Artists", "album": "American Pie"},
    )

    assert resp.status_code == 503
    data = await resp.get_json()
    assert data["success"] is False
    assert data["releases"] == []
    assert "unavailable" in data["error"].lower()
