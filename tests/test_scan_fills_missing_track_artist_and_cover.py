"""A popularity scan fills track artist MBIDs and cover relations from the release.

Reported: on a Various Artists compilation, a popularity scan left every track's
``musicbrainz_artistid`` empty and left covers marked "not a cover", while a
manual album lookup immediately proposed both. The release snapshot gate treated
the album as complete without the track artist MBID, and the batch metadata
extractor dropped the MusicBrainz ``cover`` relation that the manual lookup
reads.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services.popularity.popularity_sources import album_recording_batch_key


def _resolve(monkeypatch, *, track, batch=None, force_meta=False, apply=True):
    from services.popularity.stages import track_stage

    monkeypatch.setattr(track_stage, "_has_real_genres", lambda _t: True)
    monkeypatch.setattr(track_stage, "_metadata_update_allowed", lambda: apply)
    monkeypatch.setattr(
        track_stage, "_ensure_track_artist_registered", lambda *a, **k: None
    )
    monkeypatch.setattr(
        track_stage,
        "get_shared_mb_service",
        lambda: pytest.fail("a batch hit must not search or fetch"),
    )
    return track_stage._resolve_track_mb_metadata(
        track_id=track["id"],
        track=track,
        track_title=track["title"],
        track_artist=track["artist"],
        frozen_track=False,
        force_meta=force_meta,
        options={"mb_batch_metadata": batch or {}},
    )


def _track(**overrides):
    track = {
        "id": "t1",
        "title": "Aces High",
        "artist": "Children of Bodom",
        "album": "A Tribute to the Beast",
        "album_artist": "Various Artists",
        "recording_mbid": "rec-1",
        "musicbrainz_genres": '["metal"]',
        "musicbrainz_workid": "work-1",
        "disc_number": 1,
        "track_number": 2,
    }
    track.update(overrides)
    return track


def _batch_entry(**overrides):
    entry = {
        "recording_mbid": "rec-1",
        "title": "Aces High",
        "artist": "Children of Bodom",
        "artist_mbid": "artist-mbid",
        "writer": "Steve Harris",
        "work_mbid": "work-1",
        "is_cover": True,
        "is_cover_relation": True,
        "_title_match_confirmed": True,
    }
    entry.update(overrides)
    return entry


def test_release_snapshot_is_fetched_when_track_artist_mbid_is_missing():
    from services.popularity.scan_stage_runner import (
        _album_release_identity_incomplete,
    )

    complete = {
        "recording_mbid": "rec-1",
        "musicbrainz_releasetrackid": "rt-1",
        "musicbrainz_workid": "work-1",
        "genres": "Metal",
        "writer": "Steve Harris",
        "musicbrainz_artistid": "artist-mbid",
    }
    assert _album_release_identity_incomplete([complete]) is False

    missing_artist = dict(complete, musicbrainz_artistid="")
    assert _album_release_identity_incomplete([missing_artist]) is True

    checked = dict(
        missing_artist,
        artist_mbid_checked_at=datetime.now(timezone.utc),
        release_identity_checked_at=datetime.now(timezone.utc),
    )
    assert _album_release_identity_incomplete([checked]) is False

    stale_release_check = dict(
        missing_artist,
        artist_mbid_checked_at=datetime.now(timezone.utc),
        release_identity_checked_at=None,
    )
    assert _album_release_identity_incomplete([stale_release_check]) is True


def test_batch_cover_relation_and_artist_mbid_are_applied(monkeypatch):
    track = _track()
    key = album_recording_batch_key(
        track["artist"], track["title"], track["disc_number"], track["track_number"]
    )

    result = _resolve(monkeypatch, track=track, batch={key: _batch_entry()})

    payload = result["payload"]
    assert payload.get("musicbrainz_artistid") == "artist-mbid"
    assert payload.get("writer") == '["Steve Harris"]'
    assert payload.get("is_cover") is True
    assert payload.get("is_cover_reason") == "musicbrainz_cover_relation"


def test_ignored_cover_field_is_not_written(monkeypatch):
    track = _track(mb_ignored_fields='["is_cover"]')
    key = album_recording_batch_key(
        track["artist"], track["title"], track["disc_number"], track["track_number"]
    )

    result = _resolve(monkeypatch, track=track, batch={key: _batch_entry()})

    assert "is_cover" not in result["payload"]


def test_manual_cover_override_is_not_overwritten(monkeypatch):
    track = _track(cover_manual_override=True)
    key = album_recording_batch_key(
        track["artist"], track["title"], track["disc_number"], track["track_number"]
    )

    result = _resolve(monkeypatch, track=track, batch={key: _batch_entry()})

    assert "is_cover" not in result["payload"]


def test_cover_relation_is_not_applied_when_updates_are_off(monkeypatch):
    track = _track()
    key = album_recording_batch_key(
        track["artist"], track["title"], track["disc_number"], track["track_number"]
    )

    result = _resolve(
        monkeypatch, track=track, batch={key: _batch_entry()}, apply=False
    )

    assert "is_cover" not in result["payload"]


def test_stored_only_batch_entry_does_not_stamp_artist_mbid_checked(monkeypatch):
    track = _track()
    key = album_recording_batch_key(
        track["artist"], track["title"], track["disc_number"], track["track_number"]
    )

    result = _resolve(
        monkeypatch,
        track=track,
        batch={
            key: {
                "recording_mbid": "rec-1",
                "title": "Aces High",
                "identity_source": "stored",
            }
        },
    )

    assert "artist_mbid_checked_at" not in result["payload"]


def test_fresh_recording_miss_skips_the_per_track_search(monkeypatch):
    from services.popularity.stages import track_stage

    track = _track(
        recording_mbid="",
        musicbrainz_workid="",
        recording_mbid_checked_at=datetime.now(timezone.utc),
    )
    monkeypatch.setattr(track_stage, "_has_real_genres", lambda _t: True)
    monkeypatch.setattr(track_stage, "_metadata_update_allowed", lambda: True)
    monkeypatch.setattr(
        track_stage,
        "get_shared_mb_service",
        lambda: pytest.fail("a fresh confirmed miss must not re-search"),
    )

    result = track_stage._resolve_track_mb_metadata(
        track_id=track["id"],
        track=track,
        track_title=track["title"],
        track_artist=track["artist"],
        frozen_track=False,
        force_meta=True,
        options={},
    )

    assert "recording_mbid" not in result["payload"]


def test_album_release_snapshot_skips_per_track_work_fallback(monkeypatch):
    from services.popularity.stages import track_stage

    track = _track(musicbrainz_workid="")
    key = album_recording_batch_key(
        track["artist"], track["title"], track["disc_number"], track["track_number"]
    )
    monkeypatch.setattr(track_stage, "_has_real_genres", lambda _t: True)
    monkeypatch.setattr(track_stage, "_metadata_update_allowed", lambda: True)
    monkeypatch.setattr(
        track_stage,
        "get_shared_mb_service",
        lambda: pytest.fail("the release snapshot already checked work-rels"),
    )

    result = track_stage._resolve_track_mb_metadata(
        track_id=track["id"],
        track=track,
        track_title=track["title"],
        track_artist=track["artist"],
        frozen_track=False,
        force_meta=False,
        options={
            "album_release_resolved": True,
            "mb_batch_metadata": {
                key: {
                    "recording_mbid": "rec-1",
                    "identity_source": "release",
                }
            },
        },
    )

    assert "musicbrainz_workid" not in result["payload"]


def test_scan_album_retry_handler_requeues_when_still_parked(monkeypatch):
    from services.enrichment import musicbrainz_retry_queue as queue

    monkeypatch.setattr(
        "services.popularity.pipeline.run_popularity_scan",
        lambda **kwargs: {"parked_albums": 1},
    )

    with pytest.raises(RuntimeError, match="still unavailable"):
        queue._execute_scan_album({"artist": "A", "album": "B"})


def test_scan_album_retry_handler_returns_completed_result(monkeypatch):
    from services.enrichment import musicbrainz_retry_queue as queue

    monkeypatch.setattr(
        "services.popularity.pipeline.run_popularity_scan",
        lambda **kwargs: {"success": True, "parked_albums": 0},
    )

    result = queue._execute_scan_album({"artist": "A", "album": "B"})

    assert result["success"] is True


def test_stored_only_batch_entry_does_not_suppress_forced_lookup(monkeypatch):
    from services.popularity.stages import track_stage

    track = _track()
    key = album_recording_batch_key(
        track["artist"], track["title"], track["disc_number"], track["track_number"]
    )
    calls = []

    class _MB:
        def lookup_recording_metadata(self, title, artist, **kwargs):
            calls.append((title, artist, kwargs.get("mbid")))
            return {
                "recording_mbid": "rec-1",
                "title": title,
                "artist": artist,
                "artist_mbid": "artist-mbid",
                "writer": "Steve Harris",
                "work_mbid": "work-1",
                "is_cover": True,
                "is_cover_relation": True,
                "confidence": 1.0,
            }

        def get_composers_for_recording(self, *a, **k):
            return []

    monkeypatch.setattr(track_stage, "_has_real_genres", lambda _t: True)
    monkeypatch.setattr(track_stage, "_metadata_update_allowed", lambda: True)
    monkeypatch.setattr(
        track_stage, "_ensure_track_artist_registered", lambda *a, **k: None
    )
    monkeypatch.setattr(track_stage, "get_shared_mb_service", lambda: _MB())

    result = track_stage._resolve_track_mb_metadata(
        track_id=track["id"],
        track=track,
        track_title=track["title"],
        track_artist=track["artist"],
        frozen_track=False,
        force_meta=True,
        options={
            "mb_batch_metadata": {
                key: {
                    "recording_mbid": "rec-1",
                    "title": "Aces High",
                    "identity_source": "stored",
                }
            }
        },
    )

    assert calls == [("Aces High", "Children of Bodom", "rec-1")]
    payload = result["payload"]
    assert payload.get("musicbrainz_artistid") == "artist-mbid"
    assert payload.get("writer") == '["Steve Harris"]'
    assert payload.get("is_cover") is True
