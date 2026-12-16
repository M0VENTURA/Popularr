"""Episode-album tags: every file must agree on release dates/identities."""

from __future__ import annotations

from services.metadata.album_tag_sync_service import (
    _canonical_album_fields,
    _db_tag_candidates,
)


def _track(**overrides):
    track = {
        "id": "t1",
        "title": "Guerrilla Radio",
        "artist": "Rage Against the Machine",
        "album": "Hottest 100 (1999)",
        "album_artist": "Various Artists",
        "year": "1999",
        "release_year": "1999",
        "originalyear": "1999",
        "originaldate": "0001 \u2022 1999",
        "releasedate": "",
        "track_number": "1",
        "disc_number": "1",
    }
    track.update(overrides)
    return track


def test_canonical_dates_strip_malformed_multi_values():
    tracks = [
        _track(id="good"),
        _track(
            id="bad",
            title="Enter, Space Capsule",
            originaldate="1999",
            releasedate="1999",
            track_number="45",
        ),
    ]

    canonical = _canonical_album_fields(
        tracks,
        artist="Various Artists",
        album="Hottest 100 (1999)",
        album_year="1999",
        edition_year="1999",
        release_mbid="",
    )

    assert canonical["originaldate"] == "1999"
    assert canonical["releasedate"] == "1999"
    assert canonical["tracktotal"] == "2"


def test_all_tracks_get_the_same_canonical_dates():
    tracks = [_track(id="a"), _track(id="b", originaldate="1999", track_number="2")]

    out = [
        _db_tag_candidates(
            track,
            album_year="1999",
            perfect=False,
            edition_year="1999",
        )
        for track in tracks
    ]

    assert {row["releasedate"] for row in out} == {"1999"}
    assert {row["originaldate"] for row in out} == {"1999"}
