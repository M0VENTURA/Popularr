"""Follow-up efficiency fixes: no-op tag writes, pacer redundancy, LB shared cache."""

from __future__ import annotations

import os
import time

import httpx


class TestNoopTagWrite:
    def test_tags_already_match_marks_the_write_as_a_noop(self, monkeypatch, tmp_path):
        from services.metadata import tag_file_service as tfs

        audio = tmp_path / "x.flac"
        audio.write_bytes(b"")
        monkeypatch.setattr(tfs, "_tags_already_match", lambda *a, **k: True)

        def _must_not_write(*_a, **_k):
            raise AssertionError("_write_tags_atomic called although tags matched")

        monkeypatch.setattr(tfs, "_write_tags_atomic", _must_not_write)

        assert tfs._write_tags_to_file_impl(str(audio), {"genres": "Metal"}) is True
        assert tfs._write_outcome.changed is False

    def test_a_noop_write_does_not_stamp_or_request_a_navidrome_rescan(
        self, monkeypatch
    ):
        from services.metadata import tag_file_service as tfs
        from services.scanning import navidrome_rescan_service as rescan
        from services.scanning import reconciliation

        rescans: list[str] = []
        stamps: list[str] = []
        monkeypatch.setattr(
            rescan, "mark_rescan_required", lambda reason="": rescans.append(reason)
        )
        monkeypatch.setattr(
            reconciliation,
            "mark_local_tags_written_for_path",
            lambda path: stamps.append(path),
        )

        def _noop_impl(file_path, tags, *, force=False):
            tfs._write_outcome.changed = False
            return True

        monkeypatch.setattr(tfs, "_write_tags_to_file_impl", _noop_impl)

        assert tfs.write_tags_to_file("C:/music/x.flac", {"title": "Song"}) is True
        assert rescans == [], "an unchanged file must not trigger a Navidrome rescan"
        assert stamps == []

    def test_a_real_change_still_stamps_and_requests_a_rescan(self, monkeypatch):
        from services.metadata import tag_file_service as tfs
        from services.scanning import navidrome_rescan_service as rescan
        from services.scanning import reconciliation

        rescans: list[str] = []
        stamps: list[str] = []
        monkeypatch.setattr(
            rescan, "mark_rescan_required", lambda reason="": rescans.append(reason)
        )
        monkeypatch.setattr(
            reconciliation,
            "mark_local_tags_written_for_path",
            lambda path: stamps.append(path),
        )

        def _changed_impl(file_path, tags, *, force=False):
            tfs._write_outcome.changed = True
            return True

        monkeypatch.setattr(tfs, "_write_tags_to_file_impl", _changed_impl)

        assert tfs.write_tags_to_file("C:/music/x.flac", {"title": "Song"}) is True
        assert rescans and stamps == ["C:/music/x.flac"]


class TestPerDomainPacer:
    def test_shared_limiter_hosts_are_not_paced_again(self):
        from api_clients import http_utils

        calls: list[str] = []

        class _FakeInner:
            def handle_request(self, request):
                calls.append(str(request.url))
                return httpx.Response(200, request=request)

        for host in ("musicbrainz.org", "example-public.invalid"):
            http_utils._DOMAIN_NEXT_ALLOWED.pop(host, None)

        transport = http_utils._RetryTransport(
            retries=0, backoff=0.0, status_forcelist=()
        )
        transport._transport = _FakeInner()

        transport.handle_request(
            httpx.Request("GET", "https://musicbrainz.org/ws/2/recording/x")
        )
        assert "musicbrainz.org" not in http_utils._DOMAIN_NEXT_ALLOWED, (
            "MusicBrainz is already gated by the shared limiter — the per-process "
            "pacer must not add a second delay"
        )

        transport.handle_request(
            httpx.Request("GET", "https://example-public.invalid/x")
        )
        assert "example-public.invalid" in http_utils._DOMAIN_NEXT_ALLOWED, (
            "hosts without the shared limiter keep the per-domain pacer"
        )
        assert len(calls) == 2


class TestDiscoveredMetadataCache:
    def test_unchanged_file_is_not_reparsed(self, monkeypatch, tmp_path):
        from services.downloads import download_scan_service as svc

        audio = tmp_path / "song.mp3"
        audio.write_bytes(b"not-a-real-mp3")
        calls: list[str] = []
        monkeypatch.setattr(
            svc,
            "read_mp3_metadata",
            lambda path: calls.append(path)
            or {"artist": "A", "album": "Al", "title": "T"},
        )

        first = svc._extract_discovered_metadata(str(audio), "song.mp3")
        second = svc._extract_discovered_metadata(str(audio), "song.mp3")
        assert first == second
        assert len(calls) == 1, "the unchanged file must not be re-parsed"

        st = audio.stat()
        audio.write_bytes(b"changed-bytes")
        os.utime(audio, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        svc._extract_discovered_metadata(str(audio), "song.mp3")
        assert len(calls) == 2, "a modified file must be re-read"


class TestSharedTTLCache:
    def test_entries_are_shared_between_cache_instances(self):
        from helpers.ttl_cache import TTLCache

        first = TTLCache(shared_namespace="test_shared_ttl_ns")
        second = TTLCache(shared_namespace="test_shared_ttl_ns")

        first.set(("artist", "album"), {"releases": [1, 2]})

        assert second.get(("artist", "album")) == {"releases": [1, 2]}

    def test_clear_and_pop_remove_the_shared_entry(self):
        from helpers.ttl_cache import TTLCache

        first = TTLCache(shared_namespace="test_shared_ttl_clear")
        first.set("k1", {"v": 1})
        first.set("k2", {"v": 2})

        first.pop("k1")
        second = TTLCache(shared_namespace="test_shared_ttl_clear")
        assert second.get("k1") is None
        assert second.get("k2") == {"v": 2}

        second.clear()
        third = TTLCache(shared_namespace="test_shared_ttl_clear")
        assert third.get("k2") is None

    def test_an_expired_shared_entry_is_not_served(self):
        from helpers.ttl_cache import TTLCache

        first = TTLCache(shared_namespace="test_shared_ttl_expiry")
        first.set("k", {"v": 1}, ttl_seconds=0.05)
        time.sleep(0.1)

        second = TTLCache(shared_namespace="test_shared_ttl_expiry")
        assert second.get("k") is None


class TestCacheDiagnosticsRoutes:
    async def test_cache_stats_endpoint_returns_cache_lookups_and_breaker(self, client):
        from api_clients import musicbrainz_cache_store as store

        store.set("diag_ns_test", "k", {"v": 1})

        resp = await client.get("/api/musicbrainz/cache/stats")
        assert resp.status_code == 200
        data = await resp.get_json()
        assert data["success"] is True
        assert "cache" in data and "lookups" in data and "breaker" in data
        assert data["cache"]["namespaces"]["diag_ns_test"]["entries"] == 1

    async def test_cache_clear_endpoint_empties_the_shared_store(self, client):
        from api_clients import musicbrainz_cache_store as store

        store.set("diag_clear_ns", "k", {"v": 1})

        resp = await client.post("/api/musicbrainz/cache/clear")
        assert resp.status_code == 200
        data = await resp.get_json()
        assert data["success"] is True
        assert data["removed"] >= 1
        assert store.get("diag_clear_ns", "k") is None


class TestDiscogsSharedCache:
    def test_single_cache_is_shared_between_instances(self):
        from services.enrichment.discogs_service import DiscogsService

        class _Http:
            pass

        first = DiscogsService(token="t", http_client=_Http())
        second = DiscogsService(token="t", http_client=_Http())

        first._single_cache.set(("artist", "title"), {"is_single": True})

        assert second._single_cache.get(("artist", "title")) == {"is_single": True}


class TestListenBrainzSharedCache:
    def test_top_recordings_are_reused_across_processes(self, monkeypatch):
        from api_clients import listenbrainz as lb

        monkeypatch.setattr(lb, "_strict_throttle", lambda: None)
        artist_mbid = "shared-cache-test-mbid-1"
        calls: list[str] = []

        class _Session:
            def get(self, url, **kwargs):
                calls.append(str(url))
                return httpx.Response(
                    200,
                    json=[{"recording_mbid": "rec-1", "listen_count": 7}],
                    request=httpx.Request("GET", url),
                )

        client = lb.ListenBrainzClient(
            http_session=_Session(), enabled=True, user_token="token"
        )
        first = client.get_top_recordings_for_artist(artist_mbid)
        assert first == [{"recording_mbid": "rec-1", "listen_count": 7}]
        assert len(calls) == 1

        # Simulate a second process: no in-process entry, but the shared store.
        with lb._TOP_RECORDINGS_LOCK:
            lb._TOP_RECORDINGS_CACHE.clear()

        class _FailingSession:
            def get(self, *_a, **_k):
                raise AssertionError("shared cache miss; network must not be called")

        other = lb.ListenBrainzClient(
            http_session=_FailingSession(), enabled=True, user_token="token"
        )
        assert other.get_top_recordings_for_artist(artist_mbid) == first
