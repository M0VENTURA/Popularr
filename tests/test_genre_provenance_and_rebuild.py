"""Genre provenance: manual edits survive a rebuild, and re-builds are reversible.

Phase 2 of the genre fix:
* ``genre_source`` distinguishes a genuine user edit (``user_manual``) from
  Popularr output (``popularr_generated``) / legacy (NULL).
* ``genres_backup`` stores the pre-rebuild value once, so a rebuild is reversible.
* A rebuild preserves ``user_manual`` rows and, when asked, purges unsupported
  generated/legacy values.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import text


def _seed(db_session, **values):
    columns = {
        "id": values.pop("id"),
        "artist": values.pop("artist", "Artist"),
        "album_artist": values.pop("album_artist", "Artist"),
        "album": values.pop("album", "Album"),
        "title": values.pop("title", "Song"),
        "file_path": values.pop("file_path", "/music/a.mp3"),
    }
    columns.update(values)
    names = ", ".join(columns)
    binds = ", ".join(f":{key}" for key in columns)
    db_session.execute(
        text(f"INSERT INTO tracks ({names}) VALUES ({binds})"), columns
    )
    db_session.commit()


class TestTheSchema:
    def test_the_columns_are_declared(self):
        from db.models import Track
        from db.schema import COLUMN_REGISTRY

        assert "genre_source" in COLUMN_REGISTRY["tracks"]
        assert "genres_backup" in COLUMN_REGISTRY["tracks"]
        assert "genre_source" in Track.__table__.c
        migration = (
            Path(__file__).resolve().parent.parent
            / "migrations/versions/044_tracks_genre_provenance.py"
        )
        assert migration.exists()
        body = migration.read_text(encoding="utf-8")
        assert "genre_source" in body and "genres_backup" in body


class TestPersist:
    def test_persist_stamps_provenance_and_a_one_time_backup(self, db_session):
        db_session.execute(text("DELETE FROM tracks"))
        _seed(db_session, id="t1", genres="Old Genre")
        db_session.commit()

        from services.enrichment import genre_resync_service as svc

        svc._persist([("t1", "New Genre")])
        db_session.expire_all()
        row = db_session.execute(
            text(
                "SELECT genres, genre_source, genres_backup FROM tracks "
                "WHERE id = 't1'"
            )
        ).fetchone()
        assert row[0] == "New Genre"
        assert row[1] == "popularr_generated"
        assert row[2] == "Old Genre", "the pre-rebuild value must be kept once"

        # A second rebuild must NOT overwrite the original backup.
        svc._persist([("t1", "Newer Genre")])
        db_session.expire_all()
        row = db_session.execute(
            text("SELECT genres, genres_backup FROM tracks WHERE id = 't1'")
        ).fetchone()
        assert row[0] == "Newer Genre"
        assert row[1] == "Old Genre"


class TestRebuildPreservesManual:
    def _seed_pair(self, db_session):
        db_session.execute(text("DELETE FROM tracks"))
        for tid, source in (("t-manual", "user_manual"), ("t-gen", "popularr_generated")):
            _seed(
                db_session,
                id=tid,
                genres="Pop",
                genre_source=source,
                musicbrainz_genres='["Rock"]',
                discogs_genres='["Rock"]',
            )
        db_session.commit()

    def test_a_user_manual_row_is_never_rewritten(self, db_session):
        self._seed_pair(db_session)
        from services.enrichment import genre_resync_service as svc

        result = svc.resync_genres(dry_run=True)
        changed_ids = {c["track_id"] for c in result["changed_tracks"]}
        assert "t-manual" not in changed_ids, (
            "a genuine user genre edit must be preserved by a rebuild"
        )

    def test_purge_unsupported_clears_a_no_evidence_row(self, db_session):
        db_session.execute(text("DELETE FROM tracks"))
        _seed(
            db_session, id="t-stale", genres="Stale Blend",
            genre_source="popularr_generated",
        )
        db_session.commit()
        from services.enrichment import genre_resync_service as svc

        result = svc.resync_genres(dry_run=True, purge_unsupported=True)
        changed = {c["track_id"]: c for c in result["changed_tracks"]}
        assert "t-stale" in changed, "a no-evidence stale value must be purgeable"
        assert changed["t-stale"]["after"] == ""
        assert "NO_ALLOWED_EVIDENCE" in changed["t-stale"]["removed"]
