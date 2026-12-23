"""External Unified search: artist suggestions, similar names, and discography."""

from __future__ import annotations

from pathlib import Path

from routes import musicbrainz_routes as mb_routes

REPO_ROOT = Path(__file__).resolve().parents[1]
FLYOUT = REPO_ROOT / "test_site" / "static" / "js" / "ui" / "search-flyout.js"

COLD_MBID = "11111111-1111-1111-1111-111111111111"
COLDRAIN_MBID = "22222222-2222-2222-2222-222222222222"


class _FakeLB:
    def __init__(self, popularity=None):
        self._popularity = popularity or {}

    def get_release_group_popularity_batch(self, ids):
        return {
            mbid: dict(self._popularity.get(mbid) or {
                "total_listen_count": None,
                "total_user_count": None,
            })
            for mbid in ids
        }


class _FakeMB:
    def __init__(self):
        self.calls: list[tuple] = []

    def is_available(self) -> bool:
        return True

    def search_artists(self, query, limit=10, inc=""):
        self.calls.append(("search_artists", query))
        return [
            {
                "id": COLDRAIN_MBID,
                "name": "Coldrain",
                "sort-name": "Coldrain",
                "country": "JP",
                "type": "Group",
                "score": 82,
            },
            {
                "id": COLD_MBID,
                "name": "Cold",
                "sort-name": "Cold",
                "country": "US",
                "type": "Group",
                "score": 100,
            },
        ]

    def get(self, endpoint, *, params=None, **kwargs):
        params = dict(params or {})
        self.calls.append((endpoint, params))
        if endpoint.startswith("release-group/") and params.get("artist") == COLDRAIN_MBID:
            return {
                "release-groups": [
                    {
                        "id": "rg-coldrain",
                        "title": "The Revelation",
                        "primary-type": "Album",
                        "artist-credit": [{"name": "Coldrain"}],
                        "first-release-date": "2013-04-17",
                    }
                ],
                "release-group-count": 1,
            }
        if endpoint.startswith("release-group/") and params.get("query"):
            return {
                "release-groups": [
                    {
                        "id": "rg-cold",
                        "title": "Year of the Spider",
                        "primary-type": "Album",
                        "artist-credit": [{"name": "Cold"}],
                        "first-release-date": "2003-05-13",
                    },
                    {
                        "id": "rg-coldrain",
                        "title": "The Revelation",
                        "primary-type": "Album",
                        "artist-credit": [{"name": "Coldrain"}],
                        "first-release-date": "2013-04-17",
                    },
                ]
            }
        if endpoint.startswith("recording/") and params.get("query") == f"arid:{COLDRAIN_MBID}":
            return {
                "recordings": [
                    {
                        "id": "rec-coldrain",
                        "title": "Die Tomorrow",
                        "releases": [
                            {
                                "id": "rel-comp",
                                "title": "Metal Compilation",
                                "date": "2020-01-01",
                                "artist-credit": [{"name": "Various Artists"}],
                                "release-group": {
                                    "id": "rg-comp",
                                    "title": "Metal Compilation",
                                    "primary-type": "Album",
                                    "secondary-types": ["Compilation"],
                                    "artist-credit": [{"name": "Various Artists"}],
                                },
                            }
                        ],
                    }
                ],
                "recording-count": 1,
            }
        return {}


async def test_similar_artist_names_are_listed_without_their_albums(client, monkeypatch):
    fake = _FakeMB()
    monkeypatch.setattr(mb_routes, "_get_mb_client", lambda: fake)
    monkeypatch.setattr(mb_routes, "_dedupe_owned_releases", lambda releases: releases)

    resp = await client.post("/api/musicbrainz/search", json={"query": "Cold"})
    assert resp.status_code == 200
    data = await resp.get_json()

    artists = data.get("artists") or []
    assert [a["name"] for a in artists] == ["Cold", "Coldrain"]
    assert artists[0]["exact"] is True and artists[0]["match"] == "exact"
    assert artists[1]["exact"] is False and artists[1]["match"] == "similar"

    titles = [r["title"] for r in data["releases"]]
    assert "Year of the Spider" in titles
    assert "The Revelation" not in titles, (
        "albums of a similar-name artist must not be included before selecting it"
    )


async def test_selecting_an_artist_returns_discography_and_featured_compilations(
    client, monkeypatch
):
    fake = _FakeMB()
    monkeypatch.setattr(mb_routes, "_get_mb_client", lambda: fake)
    monkeypatch.setattr(mb_routes, "_dedupe_owned_releases", lambda releases: releases)
    from services.enrichment import listenbrainz_service as lb_service

    monkeypatch.setattr(
        lb_service,
        "get_shared_lb_client",
        lambda: _FakeLB({
            "rg-coldrain": {"total_listen_count": 1000, "total_user_count": 100},
            "rg-comp": {"total_listen_count": 500, "total_user_count": 50},
        }),
    )

    resp = await client.post(
        "/api/musicbrainz/search",
        json={
            "artist_mbid": COLDRAIN_MBID,
            "artist_name": "Coldrain",
            "include_owned": True,
        },
    )
    assert resp.status_code == 200
    data = await resp.get_json()

    releases = {r["id"]: r for r in data["releases"]}
    assert "rg-coldrain" in releases
    assert "rg-comp" in releases, "compilation appearances must be included"
    assert releases["rg-comp"]["featured"] is True
    assert releases["rg-comp"]["category"] == "Compilation"
    assert releases["rg-comp"]["listen_count"] == 500
    assert data["popularity_source"] == "listenbrainz"
    assert [r["id"] for r in data["releases"]][:2] == ["rg-coldrain", "rg-comp"], (
        "selected-artist releases must be ranked by ListenBrainz popularity"
    )
    assert not any(call[0] == "search_artists" for call in fake.calls)


async def test_selected_artist_falls_back_to_most_recent_without_listenbrainz(
    client, monkeypatch
):
    class _RecentMB(_FakeMB):
        def get(self, endpoint, *, params=None, **kwargs):
            params = dict(params or {})
            if endpoint.startswith("release-group/") and params.get("artist") == COLDRAIN_MBID:
                return {
                    "release-groups": [
                        {
                            "id": "rg-older",
                            "title": "Older Album",
                            "primary-type": "Album",
                            "artist-credit": [{"name": "Coldrain"}],
                            "first-release-date": "2010-01-01",
                        },
                        {
                            "id": "rg-newer",
                            "title": "Newer Album",
                            "primary-type": "Album",
                            "artist-credit": [{"name": "Coldrain"}],
                            "first-release-date": "2024-01-01",
                        },
                    ],
                    "release-group-count": 2,
                }
            if endpoint.startswith("recording/"):
                return {"recordings": [], "recording-count": 0}
            return {}

    monkeypatch.setattr(mb_routes, "_get_mb_client", lambda: _RecentMB())
    monkeypatch.setattr(mb_routes, "_dedupe_owned_releases", lambda releases: releases)
    from services.enrichment import listenbrainz_service as lb_service

    monkeypatch.setattr(lb_service, "get_shared_lb_client", lambda: _FakeLB())

    resp = await client.post(
        "/api/musicbrainz/search",
        json={"artist_mbid": COLDRAIN_MBID, "artist_name": "Coldrain"},
    )
    assert resp.status_code == 200
    data = await resp.get_json()
    assert data["popularity_source"] == "recent"
    assert [r["id"] for r in data["releases"]] == ["rg-newer", "rg-older"]


def test_flyout_renders_selectable_artists_and_selected_artist_state():
    source = FLYOUT.read_text(encoding="utf-8")
    assert "function mbArtistRows" in source
    assert "artist_mbid" in source
    assert "us-mb-artist-row" in source
    assert "Similar artist" in source
    assert "Exact artist" in source
    assert "us-clear-artist" in source
    assert "Featured" in source
    assert "ListenBrainz listens" in source
    assert "function renderCompilationSections" in source
    assert "Compilations — " in source
    assert "various artists" in source
