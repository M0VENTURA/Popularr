"""V2 loader/persistence/apply and comparison report."""

from __future__ import annotations

import csv
import io

from sqlalchemy import text

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.report_service import (
    build_rating_v2_comparison_csv,
)
from services.popularity.rating_v2.service import run_rating_v2


def _cfg():
    return get_rating_v2_config({
        "rating_v2": {
            "coverage": {
                "artist_min": 0.0, "album_min": 0.0, "album_tracks_min": 1,
                "minimum_catalogue_tracks": 1,
            },
            "age_normalisation": {"enabled": False},
        }
    })


def _seed(db_session):
    db_session.execute(text("DELETE FROM tracks"))
    rows = [
        ("v2a", "Artist", "Album", "One", 100_000, 10_000, 1),
        ("v2b", "Artist", "Album", "Two", 10_000, 1_000, 1),
        ("v2c", "Artist", "Album", "Three", 100, 10, 1),
    ]
    for rid, artist, album, title, listens, users, stars in rows:
        db_session.execute(text("""
            INSERT INTO tracks (
                id, artist, album, album_artist, title, year,
                listenbrainz_listens, listenbrainz_users, stars, stars_reconciled,
                single_confidence, file_path
            ) VALUES (
                :id, :artist, :album, :artist, :title, 2020,
                :listens, :users, :stars, TRUE, 'low', :path
            )
        """), {
            "id": rid, "artist": artist, "album": album, "title": title,
            "listens": listens, "users": users, "stars": stars,
            "path": f"/music/{rid}.flac",
        })
    db_session.commit()


def test_preview_writes_snapshot_but_not_diagnostics(db_session):
    _seed(db_session)
    result = run_rating_v2(apply=False, config=_cfg())
    assert result["engine"] == "v2"
    assert result["changed"] > 0
    assert result["preview_snapshot_rows"] == 3
    assert result["diagnostics_persisted"] == 0

    row = db_session.execute(text(
        "SELECT stars, v2_stars, v2_catalogue_percentile, v2_diagnostic "
        "FROM tracks WHERE id='v2a'"
    )).fetchone()
    assert row[0] == 1, "preview must not change production stars"
    assert row[1] is None, "preview must not rewrite the production diagnostics"
    assert row[2] is None
    assert row[3] is None
    csv_text = build_rating_v2_comparison_csv()
    assert "Current Stars" in csv_text
    assert "One" in csv_text
    assert ",5," in csv_text, "the preview snapshot still exposes V2 stars"
    for header in (
        "Track ID",
        "Disc #",
        "Track #",
        "Proposed Stars (pre-gate)",
        "Held By Confidence Gate",
        "Rating Confidence",
    ):
        assert header in csv_text


def test_run_rating_v2_refuses_when_engine_lock_is_busy(monkeypatch):
    import services.popularity.rating_v2.engine_lock as engine_lock

    monkeypatch.setattr(engine_lock, "try_acquire_rating_v2_engine", lambda: False)
    result = run_rating_v2(apply=False, config=_cfg())
    assert result["ok"] is False
    assert "lock" in str(result.get("error") or "").lower()


def test_confirm_local_writes_bulk_clears_only_requested_rows(db_session):
    from services.scanning.reconciliation import confirm_local_writes

    _seed(db_session)
    db_session.execute(text(
        "UPDATE tracks SET metadata_dirty_for_navidrome = TRUE"
    ))
    db_session.commit()

    changed = confirm_local_writes(["v2a", "v2b"], bulk=True)
    assert changed == 2
    rows = {
        row[0]: bool(row[1])
        for row in db_session.execute(text(
            "SELECT id, metadata_dirty_for_navidrome FROM tracks "
            "WHERE id IN ('v2a', 'v2b', 'v2c')"
        )).fetchall()
    }
    assert rows == {"v2a": False, "v2b": False, "v2c": True}


def test_preview_confidence_gate_matches_apply(db_session, monkeypatch):
    from services.popularity.rating_v2 import service as v2_service
    from services.popularity.rating_v2.engine import RatingV2Result

    _seed(db_session)

    def _low_confidence_proposals(rows, cfg):
        return {
            r["track_id"]: RatingV2Result(
                track_id=r["track_id"],
                stars=5,
                base_star=5,
                rating_confidence=0.2,
                reason="BASE_CURVE",
            )
            for r in rows
        }

    monkeypatch.setattr(v2_service, "rate_library", _low_confidence_proposals)

    preview = run_rating_v2(apply=False, config=_cfg())
    assert preview["changed"] == 0
    assert preview["confidence_held"] == 3
    row = db_session.execute(text(
        "SELECT stars, v2_stars, v2_demotion_reason "
        "FROM tracks WHERE id='v2a'"
    )).fetchone()
    assert row[0] == 1, "preview must not change production stars"
    assert row[1] is None, "preview must not rewrite the production diagnostics"
    assert row[2] is None
    preview_csv = build_rating_v2_comparison_csv(artist="Artist", album="Album")
    assert "REVIEW_LOW_CONFIDENCE" in preview_csv

    applied = run_rating_v2(
        apply=True,
        write_file_tags=False,
        sync_navidrome=False,
        config=_cfg(),
    )
    assert applied["changed"] == 0
    assert applied["confidence_held"] == 3
    after = db_session.execute(text(
        "SELECT stars, v2_stars FROM tracks WHERE id='v2a'"
    )).fetchone()
    assert after[0] == 1 and after[1] == 1
    # Apply clears the preview snapshot so the report reads the applied rows.
    assert "REVIEW_LOW_CONFIDENCE" in build_rating_v2_comparison_csv()


def test_preview_reports_progress_stages(db_session):
    _seed(db_session)
    stages: list[tuple[float, str]] = []

    run_rating_v2(
        apply=False,
        config=_cfg(),
        progress=lambda percent, detail: stages.append((percent, detail)),
    )

    assert stages, "a background V2 preview must report stage progress"
    assert [pct for pct, _ in stages] == sorted(pct for pct, _ in stages)
    assert any("Loading scored tracks" in detail for _, detail in stages)
    assert any("rating catalogue" in detail for _, detail in stages)
    assert any("Writing V2 preview snapshot" in detail for _, detail in stages)


def test_confidence_gate_held_five_star_keeps_a_route(db_session, monkeypatch):
    from services.popularity.rating_v2 import service as v2_service
    from services.popularity.rating_v2.engine import RatingV2Result
    from services.popularity.rating_v2.report_service import load_preview_snapshot

    _seed(db_session)
    db_session.execute(text("UPDATE tracks SET stars = 5 WHERE id = 'v2a'"))
    db_session.commit()

    def _low_confidence(rows, cfg):
        return {
            r["track_id"]: RatingV2Result(
                track_id=r["track_id"],
                stars=1,
                base_star=1,
                rating_confidence=0.2,
                reason="BASE_CURVE",
            )
            for r in rows
        }

    monkeypatch.setattr(v2_service, "rate_library", _low_confidence)
    preview = run_rating_v2(apply=False, config=_cfg())
    assert preview["confidence_held"] >= 1

    snapshot = load_preview_snapshot() or []
    target = next(r for r in snapshot if r.get("title") == "One")
    assert target["v2_stars"] == 5, "the gate keeps the previous five-star rating"
    assert target["v2_five_star_route"] == "PRESERVED_REVIEW_LOW_CONFIDENCE"
    assert target["v2_proposed_stars"] == 1
    assert target["rating_confidence"] == 0.2
    csv_rows = list(csv.DictReader(io.StringIO(build_rating_v2_comparison_csv())))
    csv_target = next(r for r in csv_rows if r["Track"] == "One")
    assert csv_target["Proposed Stars (pre-gate)"] == "1"
    assert csv_target["V2 Stars"] == "5"
    assert csv_target["Held By Confidence Gate"] == "yes"
    assert csv_target["Track ID"] == "v2a"


def test_apply_writes_stars_and_keeps_diagnostics(db_session):
    _seed(db_session)
    result = run_rating_v2(apply=True, write_file_tags=False, sync_navidrome=False, config=_cfg())
    assert result["file_tags"]["stars"] > 0

    row = db_session.execute(text(
        "SELECT stars, v2_stars FROM tracks WHERE id='v2a'"
    )).fetchone()
    assert row[0] == row[1] == 5


def test_apply_skips_gracefully_when_mutation_lock_is_unavailable(db_session, monkeypatch):
    from services.popularity.rating_v2 import service as v2_service

    _seed(db_session)
    monkeypatch.setattr(v2_service, "apply_v2_stars", lambda *a, **k: None)

    result = run_rating_v2(
        apply=True, write_file_tags=False, sync_navidrome=False, config=_cfg(),
    )

    assert result["ok"] is False
    assert "catalogue mutation" in result["error"].lower()
    assert "file_tags" not in result


def test_sync_reports_structured_error_when_mutation_lock_is_unavailable(
    db_session, monkeypatch,
):
    from services.popularity.rating_v2 import service as v2_service

    _seed(db_session)
    monkeypatch.setattr(v2_service, "apply_v2_stars", lambda *a, **k: None)

    result = v2_service.sync_v2_stars_to_files_and_navidrome(
        write_file_tags=False, sync_navidrome=False,
    )

    assert result["ok"] is False
    assert result["stars"] == 0
    assert "catalogue mutation" in result["error"].lower()


def test_artist_scope_writes_only_that_artist(db_session):
    _seed(db_session)
    db_session.execute(text("""
        INSERT INTO tracks (
            id, artist, album, album_artist, title, year,
            listenbrainz_listens, listenbrainz_users, stars, stars_reconciled,
            single_confidence, file_path
        ) VALUES (
            'other-artist', 'Other', 'Other Album', 'Other', 'Other Song', 2020,
            5000, 500, 3, TRUE, 'low', '/music/other.flac'
        )
    """))
    db_session.commit()

    run_rating_v2(artist="Artist", apply=False, config=_cfg())

    target = db_session.execute(text(
        "SELECT v2_stars FROM tracks WHERE id='v2a'"
    )).fetchone()
    untouched = db_session.execute(text(
        "SELECT v2_stars FROM tracks WHERE id='other-artist'"
    )).fetchone()
    assert target[0] is None
    assert untouched[0] is None
    csv_text = build_rating_v2_comparison_csv(artist="Artist")
    assert "One" in csv_text
    assert "Other Song" not in csv_text, (
        "a scoped preview snapshot must not include another artist"
    )


def test_albums_scope_writes_only_listed_albums(db_session):
    _seed(db_session)
    db_session.execute(text("""
        INSERT INTO tracks (
            id, artist, album, album_artist, title, year,
            listenbrainz_listens, listenbrainz_users, stars, stars_reconciled,
            single_confidence, file_path
        ) VALUES (
            'v2-other', 'Artist', 'Other Album', 'Artist', 'Other Song', 2020,
            5000, 500, 1, TRUE, 'low', '/music/v2-other.flac'
        )
    """))
    db_session.commit()

    run_rating_v2(
        artist="Artist",
        albums=["Album"],
        apply=False,
        config=_cfg(),
    )

    target = db_session.execute(text(
        "SELECT v2_stars FROM tracks WHERE id='v2a'"
    )).fetchone()
    other = db_session.execute(text(
        "SELECT v2_stars FROM tracks WHERE id='v2-other'"
    )).fetchone()
    assert target[0] is None
    assert other[0] is None
    csv_text = build_rating_v2_comparison_csv(album="Album")
    assert "One" in csv_text
    assert "Other Song" not in csv_text, (
        "a scoped preview snapshot must not include another album"
    )


def test_report_contains_current_and_v2(db_session):
    _seed(db_session)
    run_rating_v2(apply=False, config=_cfg())
    csv_text = build_rating_v2_comparison_csv()
    assert "Current Stars" in csv_text
    assert "V2 Stars" in csv_text
    assert "Track ID" in csv_text
    assert "v2a" in csv_text  # Track ID disambiguates same-titled library rows
    assert "One" in csv_text
