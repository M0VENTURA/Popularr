"""Reviewed CSV title/artist corrections are scoped and saved."""

from __future__ import annotations

from sqlalchemy import text

from services.metadata.album_missing_service import apply_csv_track_corrections


def _seed(db_session):
    db_session.execute(text("DELETE FROM tracks"))
    rows = [
        ("csv-a", "Old One", "Artist", "Album"),
        ("csv-b", "Old Two", "Artist", "Album"),
        ("other", "Other", "Artist", "Other Album"),
    ]
    for rid, title, artist, album in rows:
        db_session.execute(text("""
            INSERT INTO tracks (id, title, artist, album, album_artist, file_path)
            VALUES (:id, :title, :artist, :album, :artist, :path)
        """), {
            "id": rid, "title": title, "artist": artist, "album": album,
            "path": f"/music/{rid}.flac",
        })
    db_session.commit()


def test_corrections_update_only_the_named_album_tracks(db_session):
    _seed(db_session)
    result = apply_csv_track_corrections(
        "Artist",
        "Album",
        [
            {"track_id": "csv-a", "title": "Correct One", "artist": "Guest One"},
            {"track_id": "csv-b", "title": "Correct Two"},
            {"track_id": "other", "title": "Should Not Change"},
        ],
        sync_to_file=False,
    )

    assert result["success"] is True
    assert result["updated"] == 2
    assert "other" in result["skipped"]

    rows = db_session.execute(text(
        "SELECT id, title, artist FROM tracks ORDER BY id"
    )).mappings().all()
    by_id = {row["id"]: dict(row) for row in rows}
    assert by_id["csv-a"]["title"] == "Correct One"
    assert by_id["csv-a"]["artist"] == "Guest One"
    assert by_id["csv-b"]["title"] == "Correct Two"
    assert by_id["csv-b"]["artist"] == "Artist"
    assert by_id["other"]["title"] == "Other"


def test_noop_corrections_are_skipped(db_session):
    _seed(db_session)
    result = apply_csv_track_corrections(
        "Artist",
        "Album",
        [{"track_id": "csv-a", "title": "Old One", "artist": "Artist"}],
        sync_to_file=False,
    )
    assert result["updated"] == 0
    assert result["skipped"] == ["csv-a"]
