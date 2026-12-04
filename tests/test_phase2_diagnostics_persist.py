"""Phase 2 diagnostics are persisted with the rating result."""

from __future__ import annotations

from sqlalchemy import text

from services.popularity.rating_v2.engine import RatingV2Result
from services.popularity.rating_v2.service import persist_v2_diagnostics


def test_new_diagnostics_are_written(db_session):
    db_session.execute(text("DELETE FROM tracks"))
    db_session.execute(
        text("INSERT INTO tracks (id, artist, album, title) VALUES ('t1','A','B','S')")
    )
    db_session.commit()

    result = RatingV2Result(
        track_id="t1",
        stars=4,
        rating_mode="ARTIST_ALBUM",
        lb_sample_confidence="FULL",
        shrunk_catalogue_percentile=0.73,
        album_percentile_status="OK",
        five_star_candidate=False,
        upper_tier_rank=2,
        single_cap_exception=True,
        version_collision=False,
        rating_confidence=0.81,
        rating_input_hash="abc123",
        rating_config_version="cfg1",
        age_cohort_id="731d+",
        age_cohort_version="1",
        single_identity_confidence=0.75,
        single_campaign_confidence=1.0,
        single_confidence_class="HIGH",
        single_timing_class="ALBUM_CYCLE_SINGLE",
        single_match_type="high",
        single_release_date="2020-01-01",
    )
    persist_v2_diagnostics({"t1": result})
    db_session.expire_all()
    row = db_session.execute(
        text(
            "SELECT rating_mode, lb_sample_confidence, shrunk_catalogue_percentile, "
            "album_percentile_status, five_star_candidate, upper_tier_rank, "
            "single_cap_exception, version_collision, rating_confidence, "
            "rating_input_hash, rating_config_version, age_cohort_id, "
            "age_cohort_version, single_identity_confidence, "
            "single_campaign_confidence, single_confidence_class, "
            "single_timing_class, single_match_type, single_release_date "
            "FROM tracks WHERE id='t1'"
        )
    ).fetchone()
    assert row[0] == "ARTIST_ALBUM"
    assert row[1] == "FULL"
    assert abs(row[2] - 0.73) < 1e-9
    assert row[3] == "OK"
    assert not row[4]
    assert row[5] == 2
    assert row[6]
    assert not row[7]
    assert abs(row[8] - 0.81) < 1e-9
    assert row[9] == "abc123"
    assert row[10] == "cfg1"
    assert row[11] == "731d+"
    assert row[12] == "1"
    assert abs(row[13] - 0.75) < 1e-9
    assert abs(row[14] - 1.0) < 1e-9
    assert row[15] == "HIGH"
    assert row[16] == "ALBUM_CYCLE_SINGLE"
    assert row[17] == "high"
    assert row[18] == "2020-01-01"
