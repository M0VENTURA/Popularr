"""rating_manual source, live identity evidence, and delta-run counters.

Covers the follow-ups agreed after the V2 review:

1. A genuine user rating (Navidrome ``userRating`` on import, or a manual star
   edit) is flagged ``rating_manual``; V2 preserves ONLY flagged rows, while a
   legacy/automatic ``popularity_frozen`` row is ``LEGACY_OVERRIDE``.
2. A bare "live" word in a studio title ("Live and Learn") is not a live VERSION
   for identity/collision purposes.
3. The Navidrome delta run reports re-imported vs skipped albums (read-only
   instrumentation; the delta SOURCE is not changed).
"""

from __future__ import annotations

import inspect
from pathlib import Path

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import rate_library, version_kind


def _row(rid, **kw):
    base = {
        "id": rid,
        "track_id": rid,
        "artist": "Artist",
        "album_artist": "Artist",
        "album": "Album",
        "title": f"Song {rid}",
        "year": 2020,
        "releasedate": "",
        "listenbrainz_listens": 1000,
        "listenbrainz_users": 100,
        "stars": 3,
    }
    base.update(kw)
    return base


def _cfg(**overrides):
    rating = {
        "coverage": {
            "artist_min": 0.0, "album_min": 0.0, "album_tracks_min": 1,
            "minimum_catalogue_tracks": 1,
        },
        "age_normalisation": {"enabled": False},
    }
    rating.update(overrides)
    return get_rating_v2_config({"rating_v2": rating})


class TestRatingManualSource:
    def test_payload_does_not_infer_manual_from_a_navidrome_rating(self):
        """A rating that merely exists in the file/Navidrome is NOT provenance."""
        from services.scanning.payload_builder import build_track_payload

        payload = build_track_payload(
            track={"id": "t1", "title": "Song", "artist": "Artist"},
            album_name="Album",
            album_artist_value="Artist",
            canonical_artist_name="Artist",
            extracted={"stars": 4, "file_path": "/music/a.mp3"},
        )
        assert "rating_manual" not in payload
        assert "rating_source" not in payload

    def test_payload_does_not_clear_manual_without_a_user_rating(self):
        from services.scanning.payload_builder import build_track_payload

        payload = build_track_payload(
            track={"id": "t1", "title": "Song", "artist": "Artist"},
            album_name="Album",
            album_artist_value="Artist",
            canonical_artist_name="Artist",
            extracted={"stars": 0, "file_path": "/music/a.mp3"},
        )
        assert "rating_manual" not in payload, (
            "an import with no user rating must not demote an app-side manual edit"
        )

    def test_engine_preserves_a_user_rated_row(self):
        rows = [
            _row("u", popularity_frozen=True, rating_source="user", stars=5,
                 listens=100_000, users=10_000),
            _row("n", listens=1_000, users=100),
        ]
        result = rate_library(rows, _cfg())["u"]
        assert result.preserved
        assert "USER_MANUAL_RATING" in result.reason
        assert "PRESERVED_USER" in result.tokens

    def test_a_rating_manual_flag_preserves_the_row(self):
        """C4 makes the explicit ``rating_manual`` flag authoritative."""
        rows = [
            _row("m", popularity_frozen=True, rating_manual=True, stars=5,
                 listens=100_000, users=10_000),
            _row("n", listens=1_000, users=100),
        ]
        result = rate_library(rows, _cfg())["m"]
        assert result.preserved
        assert result.stars == 5
        assert result.rating_origin == "user"

    def test_engine_treats_a_flagless_freeze_as_legacy(self):
        rows = [
            _row("l", popularity_frozen=True, stars=5,
                 listens=100_000, users=10_000),
            _row("n", listens=1_000, users=100),
        ]
        result = rate_library(rows, _cfg(legacy_frozen={"migrate": False}))["l"]
        assert result.preserved
        assert "LEGACY_OVERRIDE" in result.reason
        assert "PRESERVED_LEGACY" in result.tokens

    def test_default_migrates_a_legacy_freeze(self):
        """A file/Navidrome rating is not a user choice; V2 replaces it."""
        rows = [
            _row("l", popularity_frozen=True, stars=5,
                 listens=100_000, users=10_000),
            _row("n", listens=1_000, users=100),
        ]
        result = rate_library(rows, _cfg())["l"]
        assert not result.preserved
        assert "LEGACY_FROZEN_MIGRATED" in result.reason

    def test_schema_model_and_migration_declare_the_column(self):
        from db.models import Track
        from db.schema import COLUMN_REGISTRY

        assert "rating_manual" in COLUMN_REGISTRY["tracks"]
        assert "rating_manual" in Track.__table__.c
        migration = (
            Path(__file__).resolve().parent.parent
            / "migrations/versions/043_tracks_rating_manual.py"
        )
        assert migration.exists()
        assert "rating_manual" in migration.read_text(encoding="utf-8")


class TestLiveIdentityEvidence:
    def test_a_bare_live_word_is_not_a_live_version(self):
        for title in ("Live and Learn", "Live for the Kill", "Let Live"):
            assert version_kind(_row("1", title=title)) is None, (
                f"{title!r} is a studio song, not a live version"
            )

    def test_an_explicit_live_marker_is_a_live_version(self):
        assert version_kind(_row("1", title="Song (Live)")) == "live"
        assert version_kind(_row("1", title="Song - Live")) == "live"
        assert version_kind(_row("1", title="Song", is_live=1)) == "live"

    def test_a_bare_live_word_is_not_preserved_by_the_collision_guard(self):
        rows = [
            _row("1", title="Live and Learn", listens=100_000, users=10_000),
            _row("2", listens=5_000, users=500),
            _row("3", listens=100, users=10),
        ]
        result = rate_library(rows, _cfg())["1"]
        assert result.diagnostic != "LB_VERSION_COLLISION"
        assert not result.preserved


class TestDeltaInstrumentation:
    def test_the_import_reports_album_counters(self):
        from services.scanning import navidrome_import as imp

        source = inspect.getsource(imp.scan_artist_to_db)
        assert '"albums_skipped"' in source
        assert '"albums_reimported"' in source

    def test_the_pipeline_logs_a_delta_summary(self):
        from services.scanning.pipelines import navidrome_pipeline as pipe

        source = inspect.getsource(pipe.run_navidrome_import_scan)
        assert "Delta run:" in source
        assert "_run_stats" in source
        assert "albums_reimported" in source
