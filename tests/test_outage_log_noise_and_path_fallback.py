"""Improvements from the outage log: cached data survives the breaker, drop
logging is quiet, and Navidrome import path matching is case-insensitive.
"""

from __future__ import annotations

import time

import api_clients.musicbrainz_http as mb
from services.scanning.reconciliation import path_keys


class _NeverCalled:
    def get(self, *_args, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("no network request may be made while the breaker is open")


class TestTheBreakerStillServesCachedData:
    def test_a_recently_confirmed_payload_is_returned(self, monkeypatch):
        mb._ETAG_CACHE.clear()
        monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", time.monotonic() + 60)
        client = mb.MusicBrainzHttpClient(http_session=_NeverCalled(), enabled=True)
        key = mb._etag_cache_key("artist/cached", {})
        mb._ETAG_CACHE.set(key, [None, {"artists": [{"id": "cached"}]}, time.monotonic()])

        assert client.get("artist/cached") == {"artists": [{"id": "cached"}]}

    def test_uncached_requests_return_empty_and_are_counted(self, monkeypatch):
        mb._ETAG_CACHE.clear()
        monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", time.monotonic() + 60)
        client = mb.MusicBrainzHttpClient(http_session=_NeverCalled(), enabled=True)
        before = mb.circuit_drop_count()

        assert client.get("artist/not-cached") == {}
        assert mb.circuit_drop_count() == before + 1


class TestNavidromePathFallbackIsCaseInsensitive:
    def test_case_variants_of_the_same_path_share_a_key(self):
        keys = path_keys("/music/Adema/ALBUM/01.mp3")
        assert "/music/adema/album/01.mp3" in keys, (
            "path matching must survive case differences between Windows and "
            "Linux spellings of the same file"
        )
        assert "/music/Adema/ALBUM/01.mp3" in keys
