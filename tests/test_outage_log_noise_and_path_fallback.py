"""Improvements from the outage log: cached data survives the breaker, an
uncached request waits for the breaker instead of dropping data, and Navidrome
import path matching is case-insensitive.
"""

from __future__ import annotations

import time

import api_clients.musicbrainz_http as mb
from services.scanning.reconciliation import path_keys


class _NeverCalled:
    def get(self, *_args, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("no network request may be made while the breaker is open")


class _OkSession:
    def get(self, url, **_kwargs):
        import httpx

        request = httpx.Request("GET", url)
        return httpx.Response(200, json={"ok": True}, headers={"etag": ""}, request=request)


class TestTheBreakerStillServesCachedData:
    def test_a_recently_confirmed_payload_is_returned(self, monkeypatch):
        mb._ETAG_CACHE.clear()
        monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", time.monotonic() + 60)
        client = mb.MusicBrainzHttpClient(http_session=_NeverCalled(), enabled=True)
        key = mb._etag_cache_key("artist/cached", {})
        mb._ETAG_CACHE.set(key, [None, {"artists": [{"id": "cached"}]}, time.monotonic()])

        assert client.get("artist/cached") == {"artists": [{"id": "cached"}]}

    def test_uncached_requests_wait_for_the_breaker_instead_of_dropping(
        self, monkeypatch
    ):
        mb._ETAG_CACHE.clear()
        monkeypatch.setattr(mb, "_strict_throttle", lambda: None)
        monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", time.monotonic() + 60)
        monkeypatch.setattr(mb, "_TRANSPORT_FAILURES", 0)
        monkeypatch.setattr(mb, "_FG_WAITING", 0)
        monkeypatch.setattr(mb, "_FG_ACTIVE", 0)
        monkeypatch.setattr(mb, "_BG_INFLIGHT", 0)

        def _close_breaker_while_waiting(_seconds):
            monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", 0.0)

        monkeypatch.setattr(mb.time, "sleep", _close_breaker_while_waiting)
        client = mb.MusicBrainzHttpClient(http_session=_OkSession(), enabled=True)
        before = mb.circuit_drop_count()

        assert client.get("artist/not-cached") == {"ok": True}
        assert mb.circuit_drop_count() == before, (
            "a breaker must delay the request, never drop its data"
        )


class TestNavidromePathFallbackIsCaseInsensitive:
    def test_case_variants_of_the_same_path_share_a_key(self):
        keys = path_keys("/music/Adema/ALBUM/01.mp3")
        assert "/music/adema/album/01.mp3" in keys, (
            "path matching must survive case differences between Windows and "
            "Linux spellings of the same file"
        )
