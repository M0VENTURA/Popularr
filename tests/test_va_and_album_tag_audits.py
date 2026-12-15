from __future__ import annotations

import pytest
from sqlalchemy import text

from services.metadata import album_tag_sync_service as tag_sync
from services.metadata import va_artist_id_audit as va_audit


def _ensure_columns(session) -> None:
    existing = {
        r[1]
        for r in session.execute(text("PRAGMA table_info(tracks)")).fetchall()
    }
    for name, kind in (
        ("tracktotal", "TEXT"),
        ("disctotal", "TEXT"),
        ("musicbrainz_albumid", "TEXT"),
        ("musicbrainz_album_mbid", "TEXT"),
        ("musicbrainz_releasegroupid", "TEXT"),
        ("musicbrainz_albumartistid", "TEXT"),
        ("releasedate", "TEXT"),
        ("originaldate", "TEXT"),
        ("originalyear", "TEXT"),
        ("recordlabel", "TEXT"),
        ("releasetype", "TEXT"),
        ("releasestatus", "TEXT"),
        ("releasecountry", "TEXT"),
        ("catalognumber", "TEXT"),
        ("barcode", "TEXT"),
        ("media", "TEXT"),
        ("script", "TEXT"),
        ("language", "TEXT"),
        ("asin", "TEXT"),
        ("release_title", "TEXT"),
        ("file_tags_synced_at", "TIMESTAMP"),
    ):
        if name not in existing:
            session.execute(text(f"ALTER TABLE tracks ADD COLUMN {name} {kind}"))
    session.commit()


def test_canonical_album_fields_make_totals_and_dates_identical():
    tracks = [
        {"album": "Hottest 100 (1999)", "album_artist": "Various Artists",
         "tracktotal": "1", "disc_number": "1", "releasedate": "1999",
         "year": "1999", "originalyear": "1999", "originaldate": "1999",
         "release_year": "1999", "recordlabel": "Columbia",
         "musicbrainz_releasegroupid": "group-1"},
        {"album": "Hottest 100 (1999)", "album_artist": "Various Artists",
         "tracktotal": "", "disc_number": "1", "releasedate": "",
         "year": "1999", "originalyear": "1999", "originaldate": "1999",
         "release_year": "1999", "recordlabel": "Columbia",
         "musicbrainz_releasegroupid": "group-1"},
    ]

    out = tag_sync._canonical_album_fields(
        tracks,
        artist="Various Artists",
        album="Hottest 100 (1999)",
        album_year="1999",
        edition_year="1999",
        release_mbid="release-1",
    )

    assert out["tracktotal"] == "2"
    assert out["disctotal"] == "1"
    assert out["releasedate"] == "1999"
    assert out["musicbrainz_albumid"] == "release-1"
    assert out["recordlabel"] == "Columbia"


def test_custom_album_canonicalisation_clears_mb_identity():
    out = tag_sync._canonical_album_fields(
        [{"album": "Custom", "album_artist": "Various Artists",
          "musicbrainz_releasegroupid": "old-group"}],
        artist="Various Artists", album="Custom",
        album_year="1999", edition_year="1999",
        release_mbid="old-release", clear_identity=True,
    )
    assert out["musicbrainz_albumid"] == ""
    assert out["musicbrainz_releasegroupid"] == ""


def test_genre_chart_is_noise_and_slash_values_split():
    from services.enrichment.genre_normalization import clean_genre_values

    out = clean_genre_values("Chart; Alternative Rock/Pop Rock/Disco")
    assert "Chart" not in out
    assert out == ["Alternative Rock", "Pop Rock", "Disco"]


def test_va_audit_finds_contaminated_artist_id_and_repairs(db_session):
    _ensure_columns(db_session)
    db_session.execute(text("DELETE FROM tracks"))
    rows = [
        ("va-bad", "The Bad Touch", "Bloodhound Gang", "Various Artists",
         "Various Artists", va_audit.VA_ARTIST_MBID, va_audit.VA_ARTIST_MBID, ""),
        ("non-va", "Other", "Bloodhound Gang", "Other Album",
         "Bloodhound Gang", "bhg-real-mbid", "bhg-albumartist-mbid", ""),
    ]
    for tid, title, artist, album, album_artist, artist_id, album_artist_id, path in rows:
        db_session.execute(
            text(
                "INSERT INTO tracks (id, title, artist, album, album_artist, "
                "musicbrainz_artistid, musicbrainz_albumartistid, file_path) "
                "VALUES (:id, :title, :artist, :album, :album_artist, "
                ":artist_id, :album_artist_id, :file_path)"
            ),
            {"id": tid, "title": title, "artist": artist, "album": album,
             "album_artist": album_artist, "artist_id": artist_id,
             "album_artist_id": album_artist_id, "file_path": path},
        )
    db_session.commit()

    before = va_audit.audit_va_track_artist_ids(apply=False)
    assert before["counts"]["va_tracks"] == 1
    assert before["counts"]["contaminated"] == 1
    assert before["findings"][0]["expected_artist_mbid"] == "bhg-real-mbid"

    after = va_audit.audit_va_track_artist_ids(apply=True)
    assert after["applied"] >= 1
    stored = db_session.execute(
        text("SELECT musicbrainz_artistid FROM tracks WHERE id = 'va-bad'")
    ).scalar()
    assert stored == "bhg-real-mbid"


def test_canonicalise_album_rows_fans_fields_to_every_db_row(db_session):
    _ensure_columns(db_session)
    db_session.execute(text("DELETE FROM tracks"))
    for tid, tracktotal in (("t1", "1"), ("t2", "")):
        db_session.execute(
            text(
                "INSERT INTO tracks (id, title, artist, album, album_artist, "
                "tracktotal, year, release_year, releasedate, originaldate, "
                "originalyear, recordlabel) VALUES (:id, :id, 'Various Artists', "
                "'Hottest 100 (1999)', 'Various Artists', :tt, '1999', 1999, "
                "'1999', '1999', '1999', 'Columbia')"
            ),
            {"id": tid, "tt": tracktotal},
        )
    db_session.commit()
    tracks = [
        dict(r)
        for r in db_session.execute(
            text("SELECT * FROM tracks ORDER BY id")
        ).mappings().all()
    ]
    canonical = tag_sync._canonical_album_fields(
        tracks,
        artist="Various Artists",
        album="Hottest 100 (1999)",
        album_year="1999",
        edition_year="1999",
        release_mbid="release-1",
    )
    changed = tag_sync._canonicalise_album_rows(
        tracks, artist="Various Artists",
        album="Hottest 100 (1999)", canonical=canonical,
    )
    assert "tracktotal" in changed
    rows = db_session.execute(
        text("SELECT tracktotal, musicbrainz_albumid, releasedate, disctotal "
             "FROM tracks ORDER BY id")
    ).fetchall()
    assert {str(r[0]) for r in rows} == {"2"}
    assert {str(r[1]) for r in rows} == {"release-1"}
    assert {str(r[2]) for r in rows} == {"1999"}
    assert {str(r[3]) for r in rows} == {"1"}


def test_album_tag_audit_lists_disagreeing_albums(db_session):
    _ensure_columns(db_session)
    from services.metadata.album_tag_audit import audit_album_tag_consistency

    db_session.execute(text("DELETE FROM tracks"))
    for tid, tt in (("a1", "20"), ("a2", "")):
        db_session.execute(
            text(
                "INSERT INTO tracks (id, title, artist, album, album_artist, "
                "tracktotal, year, release_year, releasedate, originaldate, "
                "originalyear, recordlabel) VALUES (:id, :id, 'VA', "
                "'Hottest 100 (1999)', 'Various Artists', :tt, '1999', 1999, "
                "'1999', '1999', '1999', 'Columbia')"
            ),
            {"id": tid, "tt": tt},
        )
    db_session.commit()

    audit = audit_album_tag_consistency(artist="Various Artists")
    assert audit["count"] == 1
    album = audit["albums"][0]
    assert album["album"] == "Hottest 100 (1999)"
    assert "tracktotal" in album["fields"]
    assert album["fields"]["tracktotal"].get("expected") == "2"
