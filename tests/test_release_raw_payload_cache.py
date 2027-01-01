"""The raw release document is saved on first lookup and reused afterwards.

A release looked up once (scan tracklist guard, album page, download, missing
tracks) must not be fetched from MusicBrainz again by a later scan or by the
download matching — the saved tracklist and metadata are read from the database.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from db.engine import db_session, get_engine
from db.models import MusicbrainzReleasePayload, MusicbrainzReleaseRawPayload
from db.repositories import release_payload_cache as cache


@pytest.fixture(autouse=True)
def _tables():
    MusicbrainzReleasePayload.__table__.create(get_engine(), checkfirst=True)
    MusicbrainzReleaseRawPayload.__table__.create(get_engine(), checkfirst=True)
    for table in ("musicbrainz_release_payloads", "musicbrainz_release_raw_payloads"):
        with db_session() as session:
            session.execute(text(f"DELETE FROM {table}"))
    yield
    for table in ("musicbrainz_release_payloads", "musicbrainz_release_raw_payloads"):
        with db_session() as session:
            session.execute(text(f"DELETE FROM {table}"))


RELEASE_ID = "11111111-1111-1111-1111-111111111111"
GROUP_ID = "22222222-2222-2222-2222-222222222222"


def _raw_release(*, release_id=RELEASE_ID, group_id=GROUP_ID, track_title="Probe Song"):
    return {
        "id": release_id,
        "title": "Probe Album",
        "date": "2004-05-01",
        "status": "Official",
        "artist-credit": [{"name": "Probe Artist", "artist": {"id": "art-1"}}],
        "release-group": {
            "id": group_id,
            "title": "Probe Album",
            "primary-type": "Album",
            "first-release-date": "2004-05-01",
        },
        "media": [
            {
                "position": 1,
                "track-count": 1,
                "tracks": [
                    {
                        "id": "trk-1",
                        "position": 1,
                        "number": "1",
                        "title": track_title,
                        "length": 214000,
                        "recording": {
                            "id": "rec-1",
                            "title": track_title,
                            "length": 214000,
                        },
                    }
                ],
            }
        ],
    }


def _flattened_payload():
    return {
        "release_mbid": RELEASE_ID,
        "release_group_mbid": GROUP_ID,
        "release_title": "Probe Album",
        "tracks": [
            {
                "mb_title": "Probe Song",
                "track_number": 1,
                "mb_track_number": 1,
                "mb_disc_number": 1,
                "recording_mbid": "rec-1",
            }
        ],
    }


class TestRawPayloadCache:
    def test_round_trip(self):
        assert cache.store_release_raw(RELEASE_ID, _raw_release()) is True
        back = cache.get_cached_release_raw(RELEASE_ID)
        assert back == _raw_release()

    def test_a_payload_without_media_is_not_cached(self):
        assert cache.store_release_raw(RELEASE_ID, {"id": RELEASE_ID}) is False
        assert cache.get_cached_release_raw(RELEASE_ID) is None

    def test_by_group_lookup_finds_the_release(self):
        cache.store_release_raw(RELEASE_ID, _raw_release())
        found = cache.get_cached_release_raw_by_group(GROUP_ID)
        assert found is not None and found["id"] == RELEASE_ID
        assert cache.get_cached_release_raw_by_group("33333333-3333-3333-3333-333333333333") is None


class TestFirstFetchPersistsForLaterConsumers:
    def test_fetch_raw_release_stores_raw_and_flattened(self, monkeypatch):
        from services.enrichment import musicbrainz_service as mbs

        class _Client:
            def get_release(self, release_id, inc=None, timeout=None):
                return _raw_release()

        monkeypatch.setattr(mbs, "get_shared_mb_client", lambda: _Client())

        got = mbs._fetch_raw_release(RELEASE_ID)
        assert got and got["id"] == RELEASE_ID
        assert cache.get_cached_release_raw(RELEASE_ID) is not None, (
            "the raw release must be saved to the database on the first fetch"
        )
        flattened = cache.get_cached_release_payload(RELEASE_ID)
        assert flattened is not None and flattened["tracks"], (
            "the flattened payload used by downloads/proposals must be saved too"
        )

    def test_fetch_raw_payload_reuses_the_database_before_musicbrainz(self, monkeypatch):
        from services.enrichment import musicbrainz_service as mbs

        cache.store_release_raw(RELEASE_ID, _raw_release())

        def _must_not_fetch():
            raise AssertionError("the cached raw release must be used")

        monkeypatch.setattr(mbs, "get_shared_mb_service", _must_not_fetch)
        got = mbs.fetch_release_raw_payload(RELEASE_ID)
        assert got["id"] == RELEASE_ID


class TestTheScanReusesTheSavedTracklist:
    def test_the_tracklist_guard_reads_the_cached_payload_for_the_group(self, monkeypatch):
        from services.enrichment import musicbrainz_service as mbs

        cache.store_release_payload(RELEASE_ID, _flattened_payload())

        def _boom(*_a, **_k):
            raise AssertionError("the saved payload must be used — no MB lookup")

        monkeypatch.setattr(mbs, "get_musicbrainz_best_release", _boom)
        monkeypatch.setattr(mbs, "fetch_musicbrainz_release_metadata", _boom)

        similarity = mbs.release_group_tracklist_similarity(
            GROUP_ID,
            [{"title": "Probe Song"}],
            artist="Probe Artist",
            album="Probe Album",
        )
        assert similarity == 1.0

    def test_the_release_snapshot_reads_the_raw_cache(self, monkeypatch):
        from services.enrichment import album_release_snapshot as snap
        from services.enrichment import musicbrainz_service as mbs

        cache.store_release_raw(RELEASE_ID, _raw_release())

        def _boom():
            raise AssertionError("the cached raw release must be used")

        monkeypatch.setattr(mbs, "get_shared_mb_service", _boom)
        release = snap._fetch_release(RELEASE_ID)
        assert release["id"] == RELEASE_ID

    def test_the_snapshot_resolves_a_stored_group_to_the_cached_release(self, monkeypatch):
        from services.enrichment import album_release_snapshot as snap
        from services.enrichment import musicbrainz_service as mbs

        cache.store_release_raw(RELEASE_ID, _raw_release())

        def _boom(*_a, **_k):
            raise AssertionError("the cached raw release for the group must be used")

        monkeypatch.setattr(mbs, "resolve_release_id", _boom)
        tracks = [{"title": "Probe Song", "musicbrainz_releasegroupid": GROUP_ID}]
        assert snap._resolve_release_mbid("Probe Artist", "Probe Album", tracks) == RELEASE_ID
