"""V2 apply writes rating provenance + a one-time pre-V2 rollback value."""

from __future__ import annotations

from sqlalchemy import text

from services.popularity.rating_v2.engine import RatingV2Result


def _seed(db_session, **cols):
    names = ", ".join(cols)
    binds = ", ".join(f":{k}" for k in cols)
    db_session.execute(text(f"INSERT INTO tracks ({names}) VALUES ({binds})"), cols)
    db_session.commit()


def _row(db_session, tid="t1"):
    row = db_session.execute(
        text(
            "SELECT stars, rating_source, rating_engine_version, "
            "rating_updated_at, rating_migration_id, previous_stars "
            "FROM tracks WHERE id = :id"
        ),
        {"id": tid},
    ).fetchone()
    return {
        "stars": row[0], "rating_source": row[1],
        "rating_engine_version": row[2], "rating_updated_at": row[3],
        "rating_migration_id": row[4], "previous_stars": row[5],
    }


class TestApplyProvenance:
    def test_apply_stamps_source_engine_and_rollback(self, db_session):
        from services.popularity.rating_v2.service import apply_v2_stars

        db_session.execute(text("DELETE FROM tracks"))
        _seed(db_session, id="t1", artist="A", album="B", title="S", stars=5)
        db_session.commit()

        result = RatingV2Result(track_id="t1", stars=3)
        stats = apply_v2_stars(
            [{"id": "t1", "track_id": "t1", "stars": 5}],
            {"t1": result},
            migration_id="v2-test-1",
        )
        assert stats["stars"] == 1
        db_session.expire_all()
        row = _row(db_session)
        assert row["stars"] == 3
        assert row["rating_source"] == "popularr_v2"
        assert row["rating_engine_version"] == 2
        assert row["rating_migration_id"] == "v2-test-1"
        assert row["rating_updated_at"] is not None
        assert row["previous_stars"] == 5, "the pre-V2 value must be saved once"

    def test_a_second_apply_keeps_the_original_rollback_value(self, db_session):
        from services.popularity.rating_v2.service import apply_v2_stars

        db_session.execute(text("DELETE FROM tracks"))
        _seed(db_session, id="t1", artist="A", album="B", title="S", stars=5)
        db_session.commit()

        apply_v2_stars(
            [{"id": "t1", "track_id": "t1", "stars": 5}],
            {"t1": RatingV2Result(track_id="t1", stars=3)},
            migration_id="v2-test-1",
        )
        apply_v2_stars(
            [{"id": "t1", "track_id": "t1", "stars": 3}],
            {"t1": RatingV2Result(track_id="t1", stars=2)},
            migration_id="v2-test-2",
        )
        db_session.expire_all()
        row = _row(db_session)
        assert row["stars"] == 2
        assert row["previous_stars"] == 5
