"""Unified search must report failed or partial MusicBrainz lookups honestly."""

from __future__ import annotations

from pathlib import Path

from routes import musicbrainz_routes as mb_routes

REPO_ROOT = Path(__file__).resolve().parents[1]
FLYOUT = REPO_ROOT / "test_site" / "static" / "js" / "ui" / "search-flyout.js"


class _EmptyButAvailableMB:
    def is_available(self) -> bool:
        return True

    def get(self, *_args, **_kwargs):
        return {}


async def test_failed_lookup_with_an_available_breaker_is_marked_degraded(
    client, monkeypatch
):
    monkeypatch.setattr(mb_routes, "_get_mb_client", lambda: _EmptyButAvailableMB())
    monkeypatch.setattr(mb_routes, "_dedupe_owned_releases", lambda releases: releases)

    resp = await client.post(
        "/api/musicbrainz/search",
        json={"query": "Some Artist"},
    )
    assert resp.status_code == 200
    data = await resp.get_json()
    assert data["success"] is True
    assert data["degraded"] is True
    assert "failed" in data["warning"].lower()
    assert data["retry_after_seconds"] > 0


async def test_partial_result_from_a_failed_fallback_is_reported(client, monkeypatch):
    class _PartialMB:
        def __init__(self):
            self.queries = []

        def is_available(self) -> bool:
            return True

        def get(self, endpoint, *, params=None, **_kwargs):
            query = str((params or {}).get("query") or "")
            self.queries.append(query)
            if "releasegroup" in query:
                return {}
            return {
                "release-groups": [
                    {
                        "id": "rg-1",
                        "title": "Greatest Hits",
                        "primary-type": "Album",
                        "artist-credit": [{"name": "Spice Girls"}],
                        "first-release-date": "2007-11-05",
                    }
                ]
            }

    fake = _PartialMB()
    monkeypatch.setattr(mb_routes, "_get_mb_client", lambda: fake)
    monkeypatch.setattr(mb_routes, "_dedupe_owned_releases", lambda releases: releases)

    resp = await client.post(
        "/api/musicbrainz/search",
        json={"artist": "Spice Girls", "album": "Greatest Hits"},
    )
    assert resp.status_code == 200
    data = await resp.get_json()
    assert data["releases"], "the successful fallback results must still be returned"
    assert data["degraded"] is True
    assert "incomplete" in data["warning"].lower()


async def test_free_text_query_escapes_lucene_specials(client, monkeypatch):
    seen: list[str] = []

    class _RecordingMB:
        def is_available(self) -> bool:
            return True

        def get(self, endpoint, *, params=None, **_kwargs):
            seen.append(str((params or {}).get("query") or ""))
            return {"release-groups": []}

    monkeypatch.setattr(mb_routes, "_get_mb_client", lambda: _RecordingMB())
    monkeypatch.setattr(mb_routes, "_dedupe_owned_releases", lambda releases: releases)

    resp = await client.post(
        "/api/musicbrainz/search",
        json={"query": "AC/DC"},
    )
    assert resp.status_code == 200
    assert seen and r"AC\/DC" in seen[0]


def test_flyout_surfaces_degraded_search_state():
    source = FLYOUT.read_text(encoding="utf-8")
    assert "catch(() => [])" not in source, (
        "MusicBrainz failures must not be silently rendered as an empty result"
    )
    assert "mbNoticeHtml" in source
    assert "_mbState" in source
    assert "include_owned = true" in source
