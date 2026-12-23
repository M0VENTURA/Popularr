"""Single-track rescan must find the track by ID regardless of credit roles."""

from __future__ import annotations

from sqlalchemy import text

from db.repositories.library import get_scan_tracks
from services.popularity.stages.load_stage import load_candidates


def _seed(session, track_id, artist, album_artist, album, title="Song"):
    session.execute(
        text(
            "INSERT INTO tracks (id, title, artist, album, album_artist,"
            " disc_number, track_number) VALUES (:id, :title, :artist, :album,"
            " :album_artist, 1, 1)"
        ),
        {
            "id": track_id, "title": title, "artist": artist,
            "album": album, "album_artist": album_artist,
        },
    )


def test_track_id_scope_finds_a_guest_track(db_session):
    db_session.execute(text("DELETE FROM tracks"))
    _seed(db_session, "guest", "Guest Singer", "Host Band", "Host Album")
    db_session.commit()

    rows = get_scan_tracks(track_id="guest")
    assert [str(r["id"]) for r in rows] == ["guest"]

    candidates = load_candidates({"track_id_filter": "guest"})
    assert [c["artist"] for c in candidates] == ["Host Band"]
    assert [str(t["id"]) for t in candidates[0]["tracks"]] == ["guest"]


def test_track_id_scope_finds_a_va_track(db_session):
    db_session.execute(text("DELETE FROM tracks"))
    _seed(db_session, "va1", "Some Artist", "Various Artists", "Now 50")
    db_session.commit()

    rows = get_scan_tracks(track_id="va1")
    assert [str(r["id"]) for r in rows] == ["va1"]
    candidates = load_candidates({"track_id_filter": "va1"})
    assert [c["artist"] for c in candidates] == ["Various Artists"]


def test_artist_scope_matches_album_artist_not_track_artist(db_session):
    db_session.execute(text("DELETE FROM tracks"))
    _seed(db_session, "own", "Band", "Band", "Album")
    _seed(db_session, "guest", "Guest", "Other", "Other Album")
    _seed(db_session, "va-guest", "Guest", "Various Artists", "Now 50")
    _seed(db_session, "fallback", "Band", "", "Blank Album Artist")
    db_session.commit()

    assert sorted(str(r["id"]) for r in get_scan_tracks(artist="Band")) == [
        "fallback",
        "own",
    ]
    assert get_scan_tracks(artist="Guest") == [], (
        "a track where the artist is only the performer must not pull its "
        "album into the artist's scan"
    )
    assert [
        c["artist"] for c in load_candidates({"artist_filter": "Guest"})
    ] == []


def test_unknown_track_id_yields_no_candidates(db_session):
    db_session.execute(text("DELETE FROM tracks"))
    db_session.commit()
    assert load_candidates({"track_id_filter": "missing"}) == []
