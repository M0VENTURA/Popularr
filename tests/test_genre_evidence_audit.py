"""The dry-run evidence audit must show what the pipeline actually read."""

from __future__ import annotations

from sqlalchemy import text

from services.enrichment.genre_resync_service import preview_genres


def _seed(session, track_id, mbid_genres, genres):
    session.execute(
        text(
            "INSERT INTO tracks (id, title, artist, album, album_artist, genres,"
            " genre_source, musicbrainz_genres, duration, file_path)"
            " VALUES (:id, 'Flying Whales', 'Gojira', 'From Mars to Sirius',"
            " 'Gojira', :genres, 'popularr_generated', :mb, 300, '/m/x.flac')"
        ),
        {"id": track_id, "genres": genres, "mb": mbid_genres},
    )


def test_the_audit_reports_the_evidence_and_the_candidates(db_session):
    db_session.execute(text("DELETE FROM tracks"))
    _seed(db_session, "gw", "Progressive Death Metal; Death Metal", "Death Metal")
    db_session.commit()

    result = preview_genres(with_evidence_audit=True)

    assert result["dry_run"] is True
    audit = result["evidence_audit"]
    assert audit, "the audit must produce one row per track with evidence"

    row = next(r for r in audit if r["track_id"] == "gw")
    # The evidence the pipeline READ, straight from the provider columns. The
    # ``source@entity`` key form is the pipeline's own convention.
    assert "musicbrainz@track" in row["provider_columns_present"]
    assert "Progressive Death Metal" in str(row["evidence"])
    # And what it did with it.
    assert row["stored_genres"] == "Death Metal"
    assert isinstance(row["candidates"], list)
    assert "input_hash" in row


def test_a_dry_run_still_writes_nothing(db_session):
    db_session.execute(text("DELETE FROM tracks"))
    _seed(db_session, "gw2", "Progressive Death Metal", "Death Metal")
    db_session.commit()

    preview_genres(with_evidence_audit=True)

    after = db_session.execute(
        text("SELECT genres FROM tracks WHERE id = 'gw2'")
    ).scalar()
    assert after == "Death Metal", "a preview must not write genres"
