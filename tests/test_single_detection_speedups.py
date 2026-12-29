"""Regression tests for popularity/single-detection throughput fixes."""

from __future__ import annotations

import pytest

from services.enrichment import single_detection_service as sds


def test_album_popularity_override_avoids_per_track_db_stats(monkeypatch):
    import services.popularity.popularity_stats_service as pss

    calls = {"album_stats": 0}

    def _unexpected_album_stats(*args, **kwargs):
        calls["album_stats"] += 1
        raise AssertionError("calculate_album_stats must not run when override is supplied")

    monkeypatch.setattr(pss, "calculate_album_stats", _unexpected_album_stats)

    result = sds.detect_single_for_track(
        title="Track",
        artist="Artist",
        album="Album",
        album_track_count=5,
        popularity=60.0,
        album_type="album",
        use_advanced_detection=False,
        persist_result=False,
        artist_stats_override=[50, 50, 52, 48, 55, 45],
        album_popularity_override=[40.0, 50.0, 60.0, 55.0, 45.0],
    )

    assert calls["album_stats"] == 0
    assert result["decision"]["album_z"] > 0


def test_artist_scoped_single_search_does_not_call_redundant_service_fallback(monkeypatch):
    class _FakeMB:
        def __init__(self):
            self.searches = []

        def get_recording(self, mbid):
            return {"id": mbid, "title": "Deep Cut", "releases": []}

        def search_release_groups(self, query, limit=25):
            self.searches.append((query, limit))
            return []

    fake = _FakeMB()
    import services.enrichment.musicbrainz_service as mbs

    def _fallback_should_not_run():
        raise AssertionError("redundant MusicBrainzService.is_single fallback ran")

    monkeypatch.setattr(mbs, "get_shared_mb_service", _fallback_should_not_run)

    result = sds._detect_musicbrainz(
        "Deep Cut",
        "Speedup Test Artist",
        "speedup-artist-mbid",
        album_track_count=10,
        mb_client=fake,
        recording_mbid="speedup-rec-1",
        duration=180,
    )

    assert result["matched"] is False
    assert fake.searches, "the artist-scoped release-group search must still run"


def test_release_prefill_uses_full_musicbrainz_page(monkeypatch):
    from services.popularity import release_cache_service as rcs

    seen_limits = []

    class _FakeClient:
        def search_release_groups(self, query, limit=25):
            seen_limits.append(limit)
            return []

    monkeypatch.setattr(rcs, "MusicBrainzHttpClient", lambda **k: _FakeClient())
    rcs._fetch_musicbrainz_releases("Prefill Test Artist")

    assert seen_limits and all(limit == 100 for limit in seen_limits)


def test_discogs_video_skips_unrelated_master_details():
    from services.enrichment.discogs_service import DiscogsService

    fetched = []

    class _FakeHttp:
        def search_database(self, params):
            return [
                {"id": 1, "title": "An Unrelated Master"},
                {"id": 2, "title": "My Track"},
            ]

        def get_master(self, master_id):
            fetched.append(master_id)
            return {"videos": [{"title": "My Track (Official Video)"}]}

    service = DiscogsService(token="test-token", http_client=_FakeHttp())
    assert service.has_official_video("My Track", "Some Artist") is True
    assert fetched == [2], "unrelated masters must not trigger detail requests"


def test_negative_verdict_persists_by_recording_and_short_circuits(db_session, monkeypatch):
    from sqlalchemy import text

    from db.schema import TABLES_TO_ENSURE

    db_session.execute(text("DROP TABLE IF EXISTS single_verdict_cache"))
    db_session.execute(text(TABLES_TO_ENSURE["single_verdict_cache"]))
    db_session.commit()
    sds.reset_negative_single_verdict_cache()

    class _EmptyMB:
        def lookup_by_isrc(self, *args, **kwargs):
            return []

    monkeypatch.setattr(
        sds,
        "_detect_musicbrainz",
        lambda *args, **kwargs: {
            "source": "musicbrainz", "matched": False,
            "confidence": 0.0, "metadata": {},
        },
    )

    first = sds.detect_single_for_track(
        title="Deep Cut",
        artist="Cache Test Artist",
        album="Cache Test Album",
        album_track_count=10,
        popularity=40.0,
        album_type="album",
        recording_mbid="cache-test-rec-1",
        isrc="CACHE0000001",
        use_advanced_detection=False,
        persist_result=False,
        mb_client=_EmptyMB(),
    )
    assert first["is_single"] is False
    assert sds.flush_negative_single_verdict_cache(force=True) >= 1

    # Simulate a new process: drop in-memory state, keep the DB cache row.
    sds.reset_negative_single_verdict_cache()

    def _must_not_run(*args, **kwargs):
        raise AssertionError("recorded negative verdict did not short-circuit provider work")

    monkeypatch.setattr(sds, "_detect_discogs", _must_not_run)
    monkeypatch.setattr(sds, "_detect_musicbrainz", _must_not_run)

    second = sds.detect_single_for_track(
        title="Deep Cut",
        artist="Cache Test Artist",
        album="Compilation Re-release",
        album_track_count=12,
        popularity=55.0,
        album_type="album",
        recording_mbid="cache-test-rec-1",
        isrc="CACHE0000001",
        use_advanced_detection=True,
        persist_result=False,
    )
    assert second["is_single"] is False
    assert second["reasons"] == ["cached_negative_single_verdict"]
