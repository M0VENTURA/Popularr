"""Phase 5: rollback snapshot, dry-run export, provenance and validation."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
from sqlalchemy import text

from services.popularity.rating_v2 import phase5_validation as p5
from services.popularity.rating_v2.engine import RatingV2Result
from services.popularity.rating_v2.config import get_rating_v2_config


def _seed(session, track_id, *, stars=4, source=None, genre="Rock"):
    session.execute(
        text(
            "INSERT INTO tracks (id, title, artist, album, album_artist, stars,"
            " star_rating, genres, genre_source, file_path, duration, popularity,"
            " final_score, rating_source) VALUES (:id, :title, 'Artist', 'Album',"
            " 'Artist', :stars, :stars, :genre, 'original', '/m/x.flac', 200, 10,"
            " 10, :source)"
        ),
        {"id": track_id, "title": f"Song {track_id}", "stars": stars,
         "genre": genre, "source": source},
    )


class TestSnapshotRollback:
    def test_rollback_restores_stars_provenance_and_genres(self, db_session):
        db_session.execute(text("DELETE FROM tracks"))
        _seed(db_session, "t1", stars=4, source=None, genre="Rock")
        db_session.commit()
        result = p5.create_snapshot("run-test-1")
        assert result["tracks"] == 1
        with pytest.raises(ValueError):
            p5.create_snapshot("run-test-1")

        db_session.execute(text(
            "UPDATE tracks SET stars = 5, rating_source = 'popularr_v2',"
            " genres = 'Pop', genre_source = 'popularr_generated' WHERE id = 't1'"
        ))
        db_session.commit()
        assert p5.rollback(
            "run-test-1", restore_files=False, restore_navidrome=False,
            rebuild_playlists=False,
        )["restored"] == 1
        row = db_session.execute(text(
            "SELECT stars, rating_source, genres, genre_source, previous_stars"
            " FROM tracks WHERE id = 't1'"
        )).fetchone()
        assert row[0] == 4
        assert row[1] is None
        assert row[2] == "Rock"
        assert row[3] == "original"
        assert row[4] is None
        status = db_session.execute(text(
            "SELECT status FROM rating_migration_runs WHERE run_id = 'run-test-1'"
        )).scalar()
        assert status == "rolled_back"


class TestProvenance:
    def test_rating_provenance_backfill(self, db_session):
        db_session.execute(text("DELETE FROM tracks"))
        _seed(db_session, "legacy", stars=5, source=None)
        _seed(db_session, "v2", stars=5, source=None)
        db_session.execute(text(
            "UPDATE tracks SET rating_engine_version = 2 WHERE id = 'v2'"
        ))
        db_session.commit()
        result = p5.backfill_rating_provenance()
        assert result["legacy_popularr_v1"] == 1
        assert result["popularr_v2"] == 1
        rows = dict(db_session.execute(
            text("SELECT id, rating_source FROM tracks")
        ).fetchall())
        assert rows["legacy"] == "LEGACY_POPULARR_V1"
        assert rows["v2"] == "POPULARR_V2"

    def test_no_legacy_bulk_backfill_creates_user_manual_override(self, db_session):
        db_session.execute(text("DELETE FROM tracks"))
        _seed(db_session, "legacy", stars=5, source=None)
        _seed(db_session, "old-audit", stars=5, source="override_manual")
        _seed(db_session, "user", stars=3, source="user")
        _seed(db_session, "v2", stars=5, source="popularr_v2")
        db_session.commit()
        result = p5.migrate_provenance("run-test-2")
        assert result["user_manual_override"] == 0
        assert result["counts"].get("LEGACY_POPULARR_V1") == 2
        assert result["counts"].get("user") == 1
        assert result["counts"].get("POPULARR_V2") == 1

    def test_explicit_user_source_is_preserved(self):
        assert p5.classify_provenance("user", "ARTIST_ALBUM") == "user"
        assert p5.classify_provenance(
            None, "CANONICAL_INHERITANCE"
        ) == "CANONICAL_INHERITED"
        assert p5.classify_provenance(
            "user_manual_override", "ARTIST_ALBUM"
        ) == "LEGACY_POPULARR_V1"


class TestRollbackSurfaces:
    def test_rollback_rewrites_file_tags_and_navidrome(self, db_session, monkeypatch):
        import helpers.config_helpers as ch

        monkeypatch.setattr(
            ch,
            "get_metadata_update_config",
            lambda: {"update_on_files": {"genres": True}},
        )
        db_session.execute(text("DELETE FROM tracks"))
        _seed(db_session, "t-surface", stars=4, source=None, genre="Rock")
        db_session.commit()
        p5.create_snapshot("run-surface", read_file_tags=False)

        calls = {"file_rating": [], "file_genres": [], "navidrome": []}
        import services.metadata.tag_file_service as tags
        import services.navidrome.rating_sync_service as nav

        monkeypatch.setattr(
            tags, "write_rating_to_file",
            lambda path, stars: calls["file_rating"].append((path, stars)) or True,
        )
        monkeypatch.setattr(
            tags, "write_tags_to_file",
            lambda path, values, **kw: calls["file_genres"].append(values) or True,
        )
        monkeypatch.setattr(
            nav, "sync_track_rating_to_navidrome",
            lambda track_id, stars: calls["navidrome"].append((track_id, stars)) or True,
        )
        db_session.execute(text(
            "UPDATE tracks SET stars = 5, genres = 'Pop' WHERE id = 't-surface'"
        ))
        db_session.commit()
        result = p5.rollback(
            "run-surface", rebuild_playlists=False,
        )
        assert result["files_restored"] == 1
        assert result["navidrome_restored"] == 1
        assert calls["file_rating"] == [("/m/x.flac", 4)]
        assert calls["file_genres"][0]["genres"] == "Rock"
        assert calls["navidrome"] == [("t-surface", 4)]


class TestPlaylistInvariants:
    def test_lower_star_and_marker_leakage_are_reported(self, db_session):
        db_session.execute(text("DELETE FROM tracks"))
        db_session.execute(text("DELETE FROM playlist_entries WHERE playlist_id = 'pl-inv'"))
        db_session.execute(text("DELETE FROM playlists WHERE playlist_id = 'pl-inv'"))
        _seed(db_session, "selected-4", stars=4, genre="Metal")
        _seed(db_session, "omitted-5", stars=5, genre="Metal")
        _seed(db_session, "marker", stars=5, genre="Live")
        db_session.execute(text(
            "INSERT INTO playlists (playlist_id, name, source, type, song_count,"
            " managed_type) VALUES ('pl-inv', 'Metal - Top Tracks', 'navidrome',"
            " 'playlist', 3, 'genre')"
        ))
        for position, track_id in enumerate(("selected-4", "marker"), start=1):
            db_session.execute(text(
                "INSERT INTO playlist_entries (playlist_id, track_id, position)"
                " VALUES ('pl-inv', :id, :pos)"
            ), {"id": track_id, "pos": position})
        db_session.commit()
        report = p5.validate_playlist_invariants()
        assert report["lower_star_selected_while_eligible_higher_star_available"]
        assert report["core_genre_marker_leakage"]
        assert report["hard_violations"] > 0

    def test_a_music_track_with_a_marker_extra_is_not_marker_leakage(self, db_session):
        """Markers are extras on ``genres``; only marker-only tracks leak."""
        db_session.execute(text("DELETE FROM tracks"))
        db_session.execute(text("DELETE FROM playlist_entries"))
        db_session.execute(text("DELETE FROM playlists"))
        _seed(db_session, "rock-cover", stars=5, genre="Metal, Live")
        db_session.execute(text(
            "INSERT INTO playlists (playlist_id, name, source, type, song_count,"
            " managed_type) VALUES ('pl-mark', 'Metal - Top Tracks', 'navidrome',"
            " 'playlist', 1, 'genre')"
        ))
        db_session.execute(text(
            "INSERT INTO playlist_entries (playlist_id, track_id, position)"
            " VALUES ('pl-mark', 'rock-cover', 1)"
        ))
        db_session.commit()
        report = p5.validate_playlist_invariants()
        assert report["core_genre_marker_leakage"] == []

    def test_a_holiday_only_track_is_not_leakage_in_a_christmas_list(self, db_session):
        db_session.execute(text("DELETE FROM tracks"))
        db_session.execute(text("DELETE FROM playlist_entries"))
        db_session.execute(text("DELETE FROM playlists"))
        _seed(db_session, "noel", stars=5, genre="Christmas")
        db_session.execute(text(
            "INSERT INTO playlists (playlist_id, name, source, type, song_count,"
            " managed_type) VALUES ('pl-xmas', 'Christmas - Top Tracks', 'navidrome',"
            " 'playlist', 1, 'genre')"
        ))
        db_session.execute(text(
            "INSERT INTO playlist_entries (playlist_id, track_id, position)"
            " VALUES ('pl-xmas', 'noel', 1)"
        ))
        db_session.commit()
        report = p5.validate_playlist_invariants()
        assert report["core_genre_marker_leakage"] == []

    def test_various_artists_uses_the_performer_for_the_artist_cap(
        self, db_session, monkeypatch
    ):
        monkeypatch.setattr(
            "helpers.config_helpers.get_playlists_config",
            lambda: {"genre_playlists_max_per_artist": 1},
        )
        db_session.execute(text("DELETE FROM tracks"))
        db_session.execute(text("DELETE FROM playlist_entries"))
        db_session.execute(text("DELETE FROM playlists"))
        for index, artist in enumerate(("Artist One", "Artist Two")):
            _seed(db_session, f"va-{index}", stars=5, genre="Metal")
            db_session.execute(
                text("UPDATE tracks SET album_artist = 'Various Artists', artist = :a"
                     " WHERE id = :id"),
                {"a": artist, "id": f"va-{index}"},
            )
        db_session.execute(text(
            "INSERT INTO playlists (playlist_id, name, source, type, song_count,"
            " managed_type) VALUES ('pl-va', 'Metal - Top Tracks', 'navidrome',"
            " 'playlist', 2, 'genre')"
        ))
        for position, track_id in enumerate(("va-0", "va-1"), start=1):
            db_session.execute(text(
                "INSERT INTO playlist_entries (playlist_id, track_id, position)"
                " VALUES ('pl-va', :id, :pos)"
            ), {"id": track_id, "pos": position})
        db_session.commit()

        report = p5.validate_playlist_invariants()
        assert report["artist_cap_violations"] == [], (
            "Various Artists is not one act; cap on the performer"
        )

    def test_album_tier_uses_a_non_preserved_row(self):
        cfg = get_rating_v2_config()
        rows, results = [], {}
        for index in range(8):
            track_id = f"t{index}"
            rows.append({"id": track_id, "artist": "A", "album": "LP",
                         "album_artist": "A"})
            results[track_id] = RatingV2Result(
                track_id=track_id,
                stars=5 if index < 3 else 3,
                rating_mode="ARTIST_ALBUM",
                is_core_track=True,
                album_tier=None if index == 0 else "peak",
                preserved=index == 0,
            )
        report = p5.validate_album_caps(rows, results, cfg)
        assert not any(
            v["violation"] == "FIVE_ABOVE_CEILING"
            for v in report["violations"]
        ), "peak allows 3 five-star slots; NOT_APPLICABLE would use the wrong ceiling"


class TestDryRun:
    def test_export_has_identity_current_v2_and_quality_columns(
        self, db_session, tmp_path
    ):
        db_session.execute(text("DELETE FROM tracks"))
        _seed(db_session, "dry-1", stars=4)
        _seed(db_session, "dry-2", stars=3)
        db_session.commit()
        path = Path(tmp_path) / "dry.csv"
        result = p5.export_dry_run(path, run_id="dry-run-1")
        assert result["tracks"] == 2
        with path.open(encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        assert len(rows) == 2
        for required in (
            "track_id", "canonical_song_id", "current_stars", "v2_stars",
            "delta", "rating_confidence", "rating_input_hash",
            "automatic_apply_permitted",
        ):
            assert required in rows[0]
        assert result["csv_path"] == str(path)


class TestValidation:
    def test_album_five_star_ceiling_violation_is_flagged(self):
        cfg = get_rating_v2_config()
        rows, results = [], {}
        for index in range(9):
            track_id = f"c{index}"
            rows.append({"id": track_id, "artist": "A", "album": "LP",
                         "album_artist": "A"})
            results[track_id] = RatingV2Result(
                track_id=track_id, stars=5 if index < 6 else 4,
                rating_mode="ARTIST_ALBUM", is_core_track=True,
                album_tier="PEAK",
            )
        report = p5.validate_album_caps(rows, results, cfg)
        assert any(
            v["violation"] == "FIVE_ABOVE_CEILING"
            for v in report["violations"]
        )

    def test_medium_five_star_without_independent_evidence(self):
        rows = [{"id": "m", "artist": "A", "title": "S", "single_sources": ""}]
        results = {"m": RatingV2Result(
            track_id="m", stars=5, single_confidence_class="MEDIUM",
            single_identity_confidence=0.5, single_campaign_confidence=0.5,
            single_timing_class="UNKNOWN",
        )}
        report = p5.validate_singles(rows, results)
        assert report["hard_violations"] == 1
        assert report["rows"][0]["violation"] == "MEDIUM_FIVE_WITHOUT_EVIDENCE"
