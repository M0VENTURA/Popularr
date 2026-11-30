"""Provider requests must be deduplicated and bounded.

Covers the second half of the scan-efficiency audit:

* ListenBrainz metadata lookups are chunked (the whole album used to be joined
  into one unbounded GET URL);
* an artist's top recordings are shared between callers instead of refetched;
* the expensive no-MBID title fallback is cached rather than searching
  MusicBrainz again for the same title/artist;
* a release group is looked up and browsed once, not once per caller;
* a work's two include sets fold onto one cached request;
* release-group search results are cached, not just misses.
"""

from __future__ import annotations

import pytest

import api_clients.musicbrainz_http as mbh
from api_clients.listenbrainz import ListenBrainzClient

UUID = "11111111-1111-1111-1111-111111111111"


class _Session:
    def __init__(self, payload=None):
        self.calls: list[dict] = []
        self.payload = payload or {"media": []}

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {})})
        payload = self.payload

        class _Response:
            status_code = 200
            headers = {"etag": '"e"'}

            def raise_for_status(self):
                pass

            def json(self):
                return payload

        response = _Response()
        response.url = type("U", (), {"path": "/ws/2/" + url.split("/ws/2/")[-1]})()
        return response


# ---------------------------------------------------------------------------
# ListenBrainz
# ---------------------------------------------------------------------------


class TestMetadataBatchIsChunked:
    def test_a_large_album_is_split_into_bounded_requests(self):
        calls: list[list[str]] = []

        client = ListenBrainzClient()

        def fake_get(path, *, params=None, authenticated=False, timeout=None):
            mbids = str((params or {}).get("recording_mbids") or "").split(",")
            calls.append(mbids)
            return {mbid: {"tag": {"recording": []}} for mbid in mbids}

        client._get = fake_get  # type: ignore[assignment]
        ids = [f"rec-{i}" for i in range(250)]
        result = client.get_recording_metadata_batch(ids, inc="tag")

        assert len(result) == 250
        assert [len(chunk) for chunk in calls] == [100, 100, 50], (
            "the metadata list must be chunked at the provider batch size; it "
            "used to be joined into one unbounded URL"
        )


class TestTopRecordingsAreShared:
    def test_two_callers_share_one_artist_request(self, monkeypatch):
        import api_clients.listenbrainz as lb

        with lb._TOP_RECORDINGS_LOCK:
            lb._TOP_RECORDINGS_CACHE.clear()
        calls: list[str] = []

        client = ListenBrainzClient()
        payload = [{"recording_mbid": "rec-1", "recording_name": "Song"}]

        def fake_get(path, *, params=None, authenticated=False, timeout=None):
            calls.append(path)
            return payload

        client._get = fake_get  # type: ignore[assignment]
        first = client.get_top_recordings_for_artist("artist-1")
        second = client.get_top_recordings_for_artist("artist-1")
        client.get_top_recordings_for_artist("artist-2")

        assert first == second == payload
        assert len(calls) == 2, "the same artist must not be fetched twice"


class TestTheNoMbidFallbackIsCached:
    def test_the_same_title_and_artist_search_once(self, monkeypatch):
        from services.popularity import popularity_sources as ps

        ps.clear_provider_memory_caches()
        searches: list[str] = []

        class _FakeMB:
            def search_recordings(self, query, limit=10):
                searches.append(query)
                return [{
                    "id": "rec-1",
                    "title": "Song",
                    "artist-credit": [{"name": "Artist"}],
                }]

        monkeypatch.setattr(ps, "_shared_mb", lambda _client=None: _FakeMB())
        monkeypatch.setattr(
            ps,
            "lb_get_recording_popularity_batch",
            lambda mbids: {
                "rec-1": {"total_listen_count": 123, "total_user_count": 4}
            },
        )

        kwargs = dict(title="Song", artist="Artist", primary_mbid=None, isrc=None)
        first = ps.get_aggregated_listenbrainz_popularity(**kwargs)
        second = ps.get_aggregated_listenbrainz_popularity(**kwargs)
        ps.clear_provider_memory_caches()

        assert first["total_listen_count"] == second["total_listen_count"] == 123
        assert len(searches) == 1, (
            "the title/artist fallback is an MB recording search; a repeated "
            "pass must reuse the resolved result"
        )


# ---------------------------------------------------------------------------
# MusicBrainz caching
# ---------------------------------------------------------------------------


def _mb_client(session, monkeypatch):
    monkeypatch.setattr(mbh, "_strict_throttle", lambda: None)
    mbh._RELEASE_GROUP_DETAIL_CACHE.clear()
    mbh._RELEASE_BROWSE_CACHE.clear()
    mbh._RELEASE_DETAIL_CACHE.clear()
    mbh._WORK_DETAIL_CACHE.clear()
    mbh._ETAG_CACHE.clear()
    mbh._CIRCUIT_OPEN_UNTIL = 0.0
    return mbh.MusicBrainzHttpClient(http_session=session)


class TestReleaseGroupLookupsAreCached:
    def test_identical_includes_share_one_request(self, monkeypatch):
        session = _Session({"id": UUID, "genres": []})
        client = _mb_client(session, monkeypatch)

        first = client.get_release_group(UUID, inc="genres+tags")
        second = client.get_release_group(UUID, inc="genres+tags")
        client.get_release_group(UUID, inc="releases")

        assert first == second
        assert len(session.calls) == 2, "same inc must reuse; a different inc must not"

    def test_a_release_group_browse_is_cached(self, monkeypatch):
        session = _Session({"releases": [{"id": "rel-1", "media": []}]})
        client = _mb_client(session, monkeypatch)

        first = client.browse_releases_for_group(UUID, inc="media", limit=50)
        second = client.browse_releases_for_group(UUID, inc="media", limit=50)

        assert first == second
        assert len(session.calls) == 1, (
            "resolve_release_id and the edition picker browse the same group"
        )


class TestWorkIncludesFold:
    def test_two_include_sets_share_one_request(self, monkeypatch):
        session = _Session({"id": UUID, "relations": []})
        client = _mb_client(session, monkeypatch)

        client.get_work(UUID, inc="artist-rels")
        client.get_work(UUID, inc="work-rels")

        assert len(session.calls) == 1, (
            "the cover detector asks for artist-rels and work-rels for the same "
            "work; both are subsets of the canonical include"
        )
        assert session.calls[0]["params"].get("inc") == mbh._WORK_INC_FULL


class TestReleaseGroupSearchHitsAreCached:
    def test_a_match_is_reused_without_re_searching(self, monkeypatch):
        import services.enrichment.musicbrainz_service as mbs

        mbs.clear_release_caches()
        calls: list[str] = []

        class _FakeHttp:
            def search_release_groups(self, query, limit=10):
                calls.append(query)
                return [{
                    "id": "rg-1",
                    "title": "Album",
                    "artist-credit": [{"name": "Artist"}],
                    "primary-type": "Album",
                }]

        monkeypatch.setattr(mbs, "_get_local_track_count", lambda _a, _b: 0)
        service = mbs.MusicBrainzService(http_client=_FakeHttp())

        first = service.search_releasegroup_matches("Artist", "Album", limit=5)
        second = service.search_releasegroup_matches("Artist", "Album", limit=5)

        assert first and second and first[0]["id"] == second[0]["id"] == "rg-1"
        assert len(calls) == 1, "a matched release group must not be searched again"

        # force_refresh (interactive callers) still re-asks MusicBrainz.
        service.search_releasegroup_matches("Artist", "Album", limit=5, force_refresh=True)
        assert len(calls) == 2
        mbs.clear_release_caches()
