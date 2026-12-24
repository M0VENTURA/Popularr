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


async def test_unavailable_provider_returns_quickly_without_search_fallbacks(
    client, monkeypatch
):
    from routes import musicbrainz_routes as mr

    class _CountingUnavailableMB:
        def __init__(self):
            self.calls = []

        def is_available(self) -> bool:
            return False

        def get(self, endpoint, *, params=None, **_kwargs):
            self.calls.append((endpoint, dict(params or {})))
            return {}

    fake = _CountingUnavailableMB()
    monkeypatch.setattr(mr, "_get_mb_client", lambda: fake)

    resp = await client.post(
        "/api/musicbrainz/search",
        json={"artist": "Violet Orlandi", "album": "Ruining Classics, Vol. 1"},
    )

    assert resp.status_code == 200
    data = await resp.get_json()
    assert data["degraded"] is True
    assert len(fake.calls) == 1, (
        "an outage must not multiply the wait with extra fallback searches"
    )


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


async def test_local_cache_results_are_scoped_to_the_album_title(client, monkeypatch):
    from sqlalchemy import text

    from db.engine import db_session, get_engine
    from db.schema import TABLES_TO_ENSURE
    from routes import musicbrainz_routes as mr

    with get_engine().begin() as conn:
        conn.execute(text(TABLES_TO_ENSURE["missing_releases"]))
        conn.execute(text(TABLES_TO_ENSURE["musicbrainz_releases"]))
    with db_session() as session:
        session.execute(text("DELETE FROM missing_releases"))
        session.execute(
            text(
                "INSERT INTO missing_releases "
                "(artist, release_id, title, primary_type, first_release_date) VALUES "
                "('Sheryl Crow', 'rg-sheryl', 'Duets With Various Artists', 'Album', '2002-01-01'), "
                "('Various Artists', 'rg-punk', 'Punk Goes Pop, Volume 3', 'Album', '2008-01-01')"
            )
        )
        session.commit()

    monkeypatch.setattr(mr, "_get_mb_client", lambda: _UnavailableMB())
    monkeypatch.setattr(mr, "_dedupe_owned_releases", lambda releases: releases)

    resp = await client.post(
        "/api/musicbrainz/search",
        json={"artist": "Various Artists", "album": "Punk Goes Pop, Volume 3"},
    )
    assert resp.status_code == 200
    data = await resp.get_json()
    titles = [str(r.get("title") or "") for r in data["releases"]]
    assert titles == ["Punk Goes Pop, Volume 3"], (
        "an unrelated cached title containing the artist name must not match"
    )
    with get_engine().begin() as conn:
        conn.execute(text(TABLES_TO_ENSURE["missing_releases"]))
        conn.execute(text("DELETE FROM missing_releases"))


async def test_owned_album_search_falls_back_to_library_identity(
    client, monkeypatch
):
    from sqlalchemy import text

    from db.engine import db_session, get_engine
    from db.schema import TABLES_TO_ENSURE
    from routes import musicbrainz_routes as mr

    with get_engine().begin() as conn:
        conn.execute(text(TABLES_TO_ENSURE["missing_releases"]))
        conn.execute(text(TABLES_TO_ENSURE["musicbrainz_releases"]))
    with db_session() as session:
        session.execute(
            text(
                "INSERT INTO tracks "
                "(id, title, artist, album_artist, album, year, musicbrainz_releasegroupid) "
                "VALUES ('tr-local-1', 'Track', 'Various Artists', 'Various Artists', "
                "'Punk Goes Pop, Volume 3', '2008', 'rg-local-punk-3')"
            )
        )
        session.commit()

    monkeypatch.setattr(mr, "_get_mb_client", lambda: _UnavailableMB())
    monkeypatch.setattr(mr, "_dedupe_owned_releases", lambda releases: releases)

    resp = await client.post(
        "/api/musicbrainz/search",
        json={"artist": "Various Artists", "album": "Punk Goes Pop, Volume 3"},
    )
    assert resp.status_code == 200
    data = await resp.get_json()
    ids = [str(r.get("id") or "") for r in data["releases"]]
    assert "rg-local-punk-3" in ids

    with db_session() as session:
        session.execute(text("DELETE FROM tracks WHERE id = 'tr-local-1'"))
