"""One reference point for a release payload, and it must be LOSSLESS.

The old cache (``musicbrainz_releases`` / ``musicbrainz_release_tracks``) stored
8 content columns for the ~25 fields ``_flatten_release`` returns, and
``get_musicbrainz_release_metadata`` returned a cache hit EARLY — so a cached
release permanently lost ``artist_mbid``, ``release_track_mbid``, ``work_mbid``,
the writing credits and the totals. Those are exactly the fields reported as
empty after a download import.

It ALSO shared a table with the download queue's tracking rows (queue_id,
status, file_path) and its writer did ``DELETE ... WHERE release_id``, deleting
the queue's per-track rows for that release.

These tests pin the replacement: a payload table of its own, stored verbatim.
"""

from __future__ import annotations

import inspect

import pytest
from sqlalchemy import text

from db.engine import db_session, get_engine
from db.models import MusicbrainzReleasePayload
from db.repositories import release_payload_cache as cache


@pytest.fixture(autouse=True)
def _table():
    """Create the cache table in the shared in-memory DB for each test."""
    MusicbrainzReleasePayload.__table__.create(get_engine(), checkfirst=True)
    with db_session() as session:
        session.execute(text("DELETE FROM musicbrainz_release_payloads"))
    yield
    with db_session() as session:
        session.execute(text("DELETE FROM musicbrainz_release_payloads"))


def _payload(**overrides):
    """One track carrying EVERY field the import reconstructs."""
    track = {
        "disc_number": 1,
        "track_number": 7,
        "title": "Probe Song",
        "artist": "Probe Performer",
        "duration": 214,
        "recording_mbid": "rec-1",
        "isrc": "US5TA1800090",
        # The fields the old cache dropped — the whole point of this test.
        "artist_mbid": "142b343d-bf5a-428c-a64f-6d1a7566bbe9",
        "release_track_mbid": "d7c5419e-302f-49bd-bb01-592ee1a5da70",
        "work_mbid": "work-1",
        "tracktotal": "12",
        "writer": "A Writer",
        "composer": "A Composer",
        "lyricist": "A Lyricist",
        "musicbrainz_genres": "rock, alternative",
    }
    track.update(overrides)
    return {
        "release_mbid": "rel-1",
        "release_title": "Probe Album",
        "artist": "Probe Artist",
        "release_year": 2004,
        "tracks": [track],
    }


class TestTheRoundTripIsLossless:
    def test_every_field_survives(self):
        cache.store_release_payload("rel-1", _payload())

        back = cache.get_cached_release_payload("rel-1")
        assert back is not None
        track = back["tracks"][0]
        for field in (
            "isrc",
            "recording_mbid",
            "artist_mbid",
            "release_track_mbid",
            "work_mbid",
            "tracktotal",
            "writer",
            "composer",
            "lyricist",
            "musicbrainz_genres",
        ):
            assert track.get(field) == _payload()["tracks"][0][field], (
                f"{field} did not survive the cache round trip"
            )

    def test_the_whole_payload_is_identical(self):
        original = _payload()
        cache.store_release_payload("rel-1", original)
        assert cache.get_cached_release_payload("rel-1") == original

    def test_a_field_added_later_is_stored_without_a_migration(self):
        """No columns to map is the point: a new field just works."""
        original = _payload()
        original["tracks"][0]["some_future_field"] = "brand new"
        cache.store_release_payload("rel-1", original)
        back = cache.get_cached_release_payload("rel-1")
        assert back["tracks"][0]["some_future_field"] == "brand new"


class TestStoring:
    def test_a_second_store_replaces_the_payload(self):
        cache.store_release_payload("rel-2", _payload())
        updated = _payload()
        updated["tracks"][0]["title"] = "Renamed Song"
        cache.store_release_payload("rel-2", updated)

        back = cache.get_cached_release_payload("rel-2")
        assert back["tracks"][0]["title"] == "Renamed Song"
        # Replace, not append — one payload per release.
        assert len(back["tracks"]) == 1

    def test_a_payload_without_tracks_is_not_cached(self):
        """Every caller reconstructs the tracklist; an empty one is useless."""
        assert cache.store_release_payload("rel-3", {"tracks": []}) is False
        assert cache.get_cached_release_payload("rel-3") is None

    def test_a_blank_release_id_is_rejected(self):
        assert cache.store_release_payload("", _payload()) is False
        assert cache.get_cached_release_payload("") is None

    def test_invalidation_drops_the_row(self):
        cache.store_release_payload("rel-4", _payload())
        assert cache.get_cached_release_payload("rel-4") is not None
        cache.invalidate_release_payload("rel-4")
        assert cache.get_cached_release_payload("rel-4") is None

    def test_a_release_group_id_resolves_the_cached_payload(self):
        payload = _payload()
        payload["release_group_mbid"] = "rg-group-1"
        cache.store_release_payload("rel-group-1", payload)

        found = cache.get_cached_release_payload_by_group("rg-group-1")
        assert found == payload
        assert cache.get_cached_release_payload_by_group("rg-other") is None

    def test_release_metadata_group_fallback_is_used_when_fetch_fails(
        self, monkeypatch
    ):
        from services.enrichment import musicbrainz_service as mbs

        payload = _payload()
        payload["release_group_mbid"] = "rg-group-2"
        cache.store_release_payload("rel-group-2", payload)
        monkeypatch.setattr(mbs, "_fetch_raw_release", lambda *_a, **_k: {})

        found = mbs.fetch_musicbrainz_release_metadata("rg-group-2")
        assert found == payload


class TestFreshness:
    def test_a_stale_payload_is_not_served_normally(self):
        cache.store_release_payload("rel-5", _payload())
        # Pretend it was fetched long ago.
        with db_session() as session:
            session.execute(
                text(
                    "UPDATE musicbrainz_release_payloads "
                    "SET fetched_at = '2020-01-01 00:00:00' "
                    "WHERE release_id = 'rel-5'"
                )
            )
        assert cache.get_cached_release_payload("rel-5") is None

    def test_a_stale_payload_IS_available_as_a_fallback(self):
        """A MusicBrainz outage must not cost a usable tracklist."""
        cache.store_release_payload("rel-6", _payload())
        with db_session() as session:
            session.execute(
                text(
                    "UPDATE musicbrainz_release_payloads "
                    "SET fetched_at = '2020-01-01 00:00:00' "
                    "WHERE release_id = 'rel-6'"
                )
            )
        assert cache.get_cached_release_payload("rel-6", max_age_seconds=None)


class TestItIsTheSingleReferencePoint:
    def test_the_fetch_function_consults_the_cache(self):
        from services.enrichment import musicbrainz_service as mbs

        body = inspect.getsource(mbs.fetch_musicbrainz_release_metadata)
        assert "get_cached_release_payload" in body
        assert "store_release_payload" in body

    def test_the_download_wrapper_no_longer_caches_separately(self):
        from services.downloads import download_matching_service as dms

        body = inspect.getsource(dms.get_musicbrainz_release_metadata)
        assert "fetch_musicbrainz_release_metadata(release_id)" in body
        assert "get_cached_release_metadata" not in body, (
            "the lossy wrapper must not be able to return its own shape"
        )

    def test_the_legacy_track_cache_writer_is_gone(self):
        """It wrote the queue's table and had no callers."""
        source = (
            __import__("pathlib").Path("migrations/ensure_queue_startup_schema.py")
            .read_text(encoding="utf-8")
        )
        # Only the explanatory comment may mention it now.
        assert "def _cache_fm_release_metadata" not in source

    def test_the_old_cache_repository_module_is_deleted(self):
        """Its caching half is gone; its one live function moved to its owner."""
        import pathlib

        assert not pathlib.Path("db/repositories/musicbrainz_cache.py").exists(), (
            "the lossy cache module must not come back"
        )
        # The surviving queue-progress reader lives with the service that uses it.
        from services.metadata.release_service import (
            get_active_musicbrainz_releases,
        )

        assert callable(get_active_musicbrainz_releases)

    def test_the_dead_provider_genre_helpers_are_gone(self):
        """They were uncalled and pointed at the queue's wipable table."""
        from db.repositories import metadata as repo_metadata

        assert not hasattr(repo_metadata, "get_album_provider_genres")
        assert not hasattr(repo_metadata, "update_album_provider_genres")
