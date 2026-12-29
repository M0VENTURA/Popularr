"""Bounded provider caches and single-layer retry configuration."""

from __future__ import annotations

import time

from helpers.ttl_cache import TTLCache


class TestTTLCache:
    def test_entries_expire(self):
        cache = TTLCache(max_entries=10, ttl_seconds=0.02)
        cache.set("k", "v")
        assert cache.get("k") == "v"
        time.sleep(0.05)
        assert cache.get("k") is None

    def test_lru_eviction_bounds_size(self):
        cache = TTLCache(max_entries=2, ttl_seconds=60)
        cache.set("a", 1)
        cache.set("b", 2)
        assert cache.get("a") == 1  # touch a → b is now LRU
        cache.set("c", 3)
        assert cache.get("b") is None
        assert cache.get("a") == 1 and cache.get("c") == 3

    def test_negative_ttl_is_separate(self):
        cache = TTLCache(max_entries=10, ttl_seconds=60, negative_ttl_seconds=0.01)
        cache.set("miss", None, negative=True)
        assert cache.contains("miss") is True
        time.sleep(0.03)
        assert cache.contains("miss") is False


class TestAudioDbCache:
    def test_repeated_search_uses_cached_response(self):
        from api_clients import audiodb

        class _Resp:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {"artists": [{"strArtist": "A", "strArtistFanart": "x"}]}

        class _Session:
            def __init__(self):
                self.calls = 0

            def get(self, *args, **kwargs):
                self.calls += 1
                return _Resp()

        audiodb._AUDIODB_RESPONSE_CACHE.clear()
        http = _Session()
        client = audiodb.AudioDbClient(api_key="test-audiodb-key", http_session=http, enabled=True)

        first = client.search_artist("Artist")
        second = client.search_artist("Artist")

        assert first and second
        assert http.calls == 1, "second lookup must be served from the TTL cache"


class TestDiscogsCachesAreBoundedTtl:
    def test_service_caches_are_ttl_bounded(self):
        from services.enrichment.discogs_service import DiscogsService, _SERVICE_REGISTRY

        svc = DiscogsService(token="a-real-discogs-token")
        for attr in (
            "_single_cache",
            "_video_cache",
            "_artist_releases_cache",
            "_release_tracks_cache",
            "_release_detail_cache",
        ):
            assert isinstance(getattr(svc, attr), TTLCache), (
                f"{attr} must be TTL/bounded, not an unbounded dict"
            )

        # Registry is an LRU with a size cap (the last-good token survives).
        assert hasattr(_SERVICE_REGISTRY, "move_to_end")


class TestRetryLayerIsSingle:
    def test_discogs_transport_retries_are_zero(self):
        from api_clients.discogs_http import build_discogs_session

        client = build_discogs_session()
        assert client._transport._retries == 0, (
            "Discogs retries belong to the outer _request loop, not the transport"
        )

    def test_wikidata_transport_retries_are_zero(self):
        from api_clients.wikidata_http import WikidataHttpClient

        client = WikidataHttpClient()
        assert client.session._transport._retries == 0, (
            "Wikidata retries belong to the tenacity layer, not the transport"
        )
