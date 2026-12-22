"""Release-derived identity is required on a release-bound album — once.

Reported: a non-forced scan skipped "1999 - American Pie" although every track
was missing ``musicbrainz_releasetrackid``/``musicbrainz_artistid``; a manual
album lookup filled them immediately. The evidence was in the release, but
``is_album_incomplete`` never asked for it, so the album looked complete.

These pin the three-part contract:

1. a release-bound album missing the release-track/artist id forces a pass;
2. a FRESH ``release_identity_checked_at`` stamp makes the same row complete —
   the scan already checked it against the release and found no release track
   (an extra), so it must not rerun forever;
3. an album with no release is untouched, and a caller whose SELECT omits the
   new columns is untouched too.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.popularity.scan_stage_runner import is_album_incomplete

FRESH = datetime.now(timezone.utc)
STALE = datetime.now(timezone.utc) - timedelta(days=60)


def _track(**overrides):
    base = {
        "id": "t1",
        "title": "Song",
        "artist": "Artist",
        "file_path": "/music/Artist/Album/01 Song.flac",
        "final_score": 50.0,
        "musicbrainz_albumtype": "album",
        "genres": "Rock",
        "lastfm_tags": "Rock",
        "recording_mbid": "rec-1",
        "musicbrainz_album_mbid": "rel-1",
        "musicbrainz_releasegroupid": "rg-1",
        "musicbrainz_releasetrackid": "rt-1",
        "musicbrainz_artistid": "artist-1",
        "release_identity_checked_at": FRESH,
        "discogs_album_id": "",
        "discogs_genres": "",
    }
    base.update(overrides)
    return base


def test_a_release_bound_track_missing_the_release_track_id_is_incomplete():
    incomplete, reason = is_album_incomplete(
        [_track(musicbrainz_releasetrackid="", release_identity_checked_at=None)]
    )
    assert incomplete is True
    assert "release-track MBID" in reason


def test_a_release_bound_track_missing_the_artist_id_is_incomplete():
    incomplete, reason = is_album_incomplete(
        [_track(musicbrainz_artistid="", release_identity_checked_at=None)]
    )
    assert incomplete is True
    assert "artist MBID" in reason


def test_a_fresh_release_check_stamp_makes_the_same_row_complete():
    """CONTROL: the scan already checked this extra against the release."""
    incomplete, reason = is_album_incomplete(
        [_track(musicbrainz_releasetrackid="", release_identity_checked_at=FRESH)]
    )
    assert incomplete is False, reason


def test_a_stale_release_check_stamp_forces_a_retry():
    incomplete, reason = is_album_incomplete(
        [_track(musicbrainz_releasetrackid="", release_identity_checked_at=STALE)]
    )
    assert incomplete is True
    assert "release-track MBID" in reason


def test_an_album_with_no_release_is_not_forced():
    """CONTROL: a confirmed-empty release lookup does not force forever."""
    incomplete, reason = is_album_incomplete([
        _track(
            musicbrainz_album_mbid="",
            musicbrainz_releasegroupid="",
            musicbrainz_releasetrackid="",
            release_identity_checked_at=None,
            release_group_checked_at=FRESH,
        )
    ])
    assert incomplete is False, reason


def test_a_caller_without_the_new_columns_is_unaffected():
    """CONTROL: a SELECT that omits the column must not start forcing albums."""
    track = _track(musicbrainz_releasetrackid="")
    track.pop("release_identity_checked_at")

    incomplete, reason = is_album_incomplete([track])
    assert incomplete is False, reason


def test_one_unapplied_track_forces_the_whole_album():
    tracks = [
        _track(id="t1"),
        _track(
            id="t2",
            title="Other",
            musicbrainz_releasetrackid="",
            release_identity_checked_at=None,
        ),
    ]
    incomplete, reason = is_album_incomplete(tracks)
    assert incomplete is True
    assert "release-track MBID" in reason


def test_remaining_missing_musicbrainz_fields_force_and_stamp():
    missing = _track(
        musicbrainz_album_mbid="",
        musicbrainz_releasegroupid="",
        musicbrainz_albumartistid="",
        musicbrainz_artistid="",
        musicbrainz_workid="",
    )
    assert is_album_incomplete([missing])[0] is True

    fresh = dict(missing)
    fresh["album_artist_mbid_checked_at"] = FRESH
    fresh["artist_mbid_checked_at"] = FRESH
    fresh["work_mbid_checked_at"] = FRESH
    fresh["release_mbid_checked_at"] = FRESH
    fresh["release_group_checked_at"] = FRESH
    assert is_album_incomplete([fresh])[0] is False

    # Release-group present but release MBID missing: only the release-id
    # stamp is terminal.
    missing_release = dict(fresh)
    missing_release["musicbrainz_album_mbid"] = ""
    missing_release["musicbrainz_releasegroupid"] = "rg-1"
    missing_release["release_mbid_checked_at"] = None
    incomplete, reason = is_album_incomplete([missing_release])
    assert incomplete is True and "album MBID" in reason


# ---------------------------------------------------------------------------
# The stamp is written by the metadata resolver when the release was fetched
# ---------------------------------------------------------------------------


def _resolve(options):
    from services.popularity.stages import track_stage

    return track_stage._resolve_track_mb_metadata(
        track_id="t1",
        track={
            "id": "t1",
            "title": "Song",
            "artist": "Artist",
            "recording_mbid": "rec-1",
            "genres": "Rock",
        },
        track_title="Song",
        track_artist="Artist",
        frozen_track=True,
        force_meta=False,
        options={"mb_batch_metadata": {}, **options},
    )


def test_the_metadata_resolver_stamps_when_the_release_was_resolved():
    result = _resolve({"album_release_resolved": True})
    assert "release_identity_checked_at" in result["payload"]


def test_the_metadata_resolver_does_not_stamp_without_a_resolved_release():
    result = _resolve({})
    assert "release_identity_checked_at" not in result["payload"]
