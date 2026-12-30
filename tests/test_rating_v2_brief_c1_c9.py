"""Rating V2 brief C1–C9 contracts.

Covers canonical LB aggregation, LB identity suspicion, compilation
inheritance/guard, provenance fallback/gating, playlist/VA classes, final-star
audit fields, class-aware singles, album cap ordering and the C9 gate.
"""

from __future__ import annotations

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import rate_library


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
            "artist_min": 0.0,
            "album_min": 0.0,
            "album_tracks_min": 1,
            "minimum_catalogue_tracks": 1,
        },
        "age_normalisation": {"enabled": False},
    }
    rating.update(overrides)
    return get_rating_v2_config({"rating_v2": rating})


class TestCanonicalSignalAndIdentity:
    def test_companion_recordings_sum_lb_and_max_users(self):
        rows = [
            _row("r1", title="Hit", album="One", recording_mbid="rec-1",
                 listenbrainz_listens=1000, listenbrainz_users=100),
            _row("r2", title="Hit (Remastered)", album="Two",
                 recording_mbid="rec-2", listenbrainz_listens=3000,
                 listenbrainz_users=300),
            _row("x", title="Other", listenbrainz_listens=100,
                 listenbrainz_users=10),
        ]
        result = rate_library(rows, _cfg())
        assert result["r1"].lb_signal_source == "canonical"
        assert result["r1"].lb_signal == result["r2"].lb_signal
        assert result["r1"].lb_signal > result["x"].lb_signal

    def test_work_id_fallback_when_canonical_song_id_is_missing(self):
        rows = [
            _row("w1", title="", artist="", canonical_song_id="",
                 musicbrainz_workid="work-1", recording_mbid="r1",
                 album="A", listenbrainz_listens=1000,
                 listenbrainz_users=100),
            _row("w2", title="", artist="", canonical_song_id="",
                 musicbrainz_workid="work-1", recording_mbid="r2",
                 album="B", listenbrainz_listens=3000,
                 listenbrainz_users=300),
            _row("x", title="Other", artist="Other",
                 listenbrainz_listens=100, listenbrainz_users=10),
        ]
        result = rate_library(rows, _cfg())
        assert result["w1"].lb_signal_source == "work"
        assert result["w1"].lb_signal == result["w2"].lb_signal

    def test_low_recording_vs_canonical_is_flagged(self):
        rows = [
            _row("studio", title="Hit", album="Studio",
                 recording_mbid="rec-s", listenbrainz_listens=900_000,
                 listenbrainz_users=90_000),
            _row("comp", title="Hit", album="Greatest Hits",
                 is_compilation=1, recording_mbid="rec-c",
                 listenbrainz_listens=10, listenbrainz_users=1),
        ]
        result = rate_library(rows, _cfg())["comp"]
        assert result.lb_identity_suspect
        assert result.lb_identity_reason == "RECORDING_VS_CANONICAL"
        assert result.lb_signal_source == "canonical"

    def test_compilation_transcription_links_to_indexed_studio_counterpart(self):
        studio = [
            _row("studio", artist="Band", album="Studio", title="Hit",
                 recording_mbid="rec-studio", listenbrainz_listens=900_000,
                 listenbrainz_users=90_000),
            _row("other", artist="Other", album="Other Album", title="Else",
                 recording_mbid="rec-other", listenbrainz_listens=500_000,
                 listenbrainz_users=50_000),
        ]
        comp = _row(
            "comp", artist="Band", album="Hits", is_compilation=1,
            title="Hit", recording_mbid="rec-comp-live",
            listenbrainz_listens=10, listenbrainz_users=1,
        )
        result = rate_library(studio + [comp], _cfg())["comp"]
        assert result.lb_identity_suspect
        assert result.identity_link == "studio"
        assert result.lb_signal_source == "canonical"

    def test_lastfm_disagreement_flags_without_raising_from_lastfm(self):
        rows = [
            _row("b", title="B", listenbrainz_listens=100,
                 listenbrainz_users=10, lastfm_listeners=1_000_000),
        ]
        for i in range(5):
            rows.append(_row(
                f"o{i}", title=f"O{i}",
                listenbrainz_listens=100_000 * (i + 1),
                listenbrainz_users=10_000 * (i + 1),
                lastfm_listeners=10,
            ))
        result = rate_library(rows, _cfg(lastfm_enabled=True))["b"]
        assert result.lb_identity_suspect
        assert result.lb_identity_reason == "LASTFM_DISAGREES"


class TestCompilationAndAlbumClasses:
    def test_single_artist_compilation_inherits_and_has_five_guard(self):
        studio = [
            _row(f"s{i}", artist="Band", album="LP", title=f"Track {i}",
                 listenbrainz_listens=900_000 - i * 10_000,
                 listenbrainz_users=90_000 - i * 1_000)
            for i in range(10)
        ]
        comp = [
            _row("c0", artist="Band", album="Hits", album_artist="Band",
                 is_compilation=1, title="Track 0",
                 listenbrainz_listens=10, listenbrainz_users=1)
        ]
        inherited = rate_library(studio + comp, _cfg())["c0"]
        assert inherited.stars == 5
        assert inherited.rating_origin == "inherit"
        assert "INHERIT_CANONICAL" in inherited.reason
        assert inherited.album_class == "single_artist_comp"

        no_copy = [
            _row(f"c{i}", artist="Comp Band", album="Anthology",
                 album_artist="Comp Band", is_compilation=1,
                 title=f"Cover {i}",
                 listenbrainz_listens=900_000 - i * 10_000,
                 listenbrainz_users=90_000 - i * 1_000)
            for i in range(2)
        ]
        no_copy += [
            _row(f"s{i}", artist="Comp Band", album="Studio",
                 title=f"Other {i}", listenbrainz_listens=50_000,
                 listenbrainz_users=5_000)
            for i in range(10)
        ]
        results = rate_library(no_copy, _cfg())
        assert sum(1 for i in range(2) if results[f"c{i}"].stars == 5) <= 3
        assert all(
            "COMPILATION_TRACK_ARTIST" in results[f"c{i}"].reason
            for i in range(2)
        )

    def test_playlist_album_is_classified_and_never_va_absolute(self):
        rows = [
            _row("studio", artist="A", album="LP", title="Hit",
                 listenbrainz_listens=900_000, listenbrainz_users=90_000),
            _row("pl", artist="A", album="Spotify - Release Radar",
                 album_artist="Various Artists", title="Hit",
                 listenbrainz_listens=100, listenbrainz_users=10, stars=5),
        ]
        result = rate_library(rows, _cfg())["pl"]
        assert result.album_class == "playlist_album"
        assert not result.va_mode
        assert result.rating_origin == "inherit"


class TestProvenanceAndFallback:
    def test_manual_and_v2_preserved_but_legacy_falls_back(self):
        rows = [
            _row("m", title="M", stars=5, rating_manual=True,
                 listenbrainz_listens=100_000, listenbrainz_users=10_000),
            _row("v2", title="V2", stars=4, rating_origin="v2",
                 listenbrainz_listens=0, listenbrainz_users=0),
            _row("legacy", title="Legacy", stars=5,
                 listenbrainz_listens=0, listenbrainz_users=0),
            _row("score", title="Score", stars=4, raw_score=90,
                 stored_score_inputs=["lb"], listenbrainz_listens=0,
                 listenbrainz_users=0),
            _row("other", title="Other", listenbrainz_listens=100_000,
                 listenbrainz_users=10_000),
        ]
        result = rate_library(rows, _cfg())
        assert result["m"].stars == 5
        assert result["m"].rating_origin == "user"
        assert result["m"].preserved
        assert result["v2"].stars == 4 and result["v2"].preserved
        assert result["legacy"].stars == 0
        assert result["legacy"].rating_origin == "fallback"
        assert 1 <= result["score"].stars <= 3
        assert result["score"].rating_origin == "fallback"

    def test_lastfm_stored_score_is_ignored_when_lastfm_disabled(self):
        result = rate_library(
            [_row("s", title="S", stars=5, raw_score=95,
                  stored_score_inputs=["lb", "lastfm"],
                  listenbrainz_listens=0, listenbrainz_users=0)],
            _cfg(lastfm_enabled=False),
        )["s"]
        assert result.stars == 0


class TestRouteAndSingleAudit:
    def test_route_and_final_stars_are_recorded_and_live_cap_not_stale(self):
        rows = [
            _row("studio", title="Song", listenbrainz_listens=100_000,
                 listenbrainz_users=10_000),
            _row("live", title="Song (Live)", is_live=1,
                 recording_mbid="live-1", listenbrainz_listens=100_000,
                 listenbrainz_users=10_000),
            _row("o1", title="O1", listenbrainz_listens=1000,
                 listenbrainz_users=100),
            _row("o2", title="O2", listenbrainz_listens=100,
                 listenbrainz_users=10),
        ]
        live = rate_library(rows, _cfg())["live"]
        assert live.final_stars == live.stars == 4
        assert live.route_stars == 5
        assert not live.reason.endswith("LIVE_CAP_FINAL")

    def test_medium_class_overrides_legacy_high_single(self):
        rows = [
            _row("a", title="Song", single_confidence="high",
                 single_confidence_class="MEDIUM",
                 listenbrainz_listens=900_000, listenbrainz_users=90_000),
            _row("b", title="Other", listenbrainz_listens=1000,
                 listenbrainz_users=100),
        ]
        result = rate_library(rows, _cfg())["a"]
        assert result.single_confidence == "medium"
        assert "HIGH_SINGLE" not in result.reason

    def test_musicbrainz_track_count_sizes_the_cap(self):
        rows = [
            _row(f"t{i}", title=f"T{i}", album="Alb",
                 listenbrainz_listens=100_000 - i * 5_000,
                 listenbrainz_users=10_000 - i * 500)
            for i in range(9)
        ]
        rows[0]["mb_release_total_tracks"] = 25
        results = rate_library(rows, _cfg())
        assert sum(1 for r in results.values() if r.stars == 5) <= 3


class TestSchemaAndReportColumns:
    def test_new_columns_exist_in_model_registry_and_migration(self):
        from pathlib import Path
        from db.models import Track
        from db.schema import COLUMN_REGISTRY

        new_columns = {
            "rating_origin", "lb_signal_source", "lb_identity_suspect",
            "lb_identity_reason", "album_class", "v2_route_stars",
            "v2_final_stars", "stored_score_inputs",
        }
        assert new_columns <= set(COLUMN_REGISTRY["tracks"])
        assert new_columns <= set(Track.__table__.c.keys())
        migration = (
            Path(__file__).resolve().parent.parent
            / "migrations/versions/071_rating_v2_provenance_diagnostics.py"
        )
        text = migration.read_text(encoding="utf-8")
        assert all(column in text for column in new_columns)

    def test_reports_include_new_fields(self):
        from services.popularity import popularity_report_service as pop
        from services.popularity.rating_v2 import report_service as v2

        new_columns = {
            "rating_origin", "lb_signal_source", "lb_identity_suspect",
            "lb_identity_reason", "album_class", "v2_route_stars",
            "v2_final_stars", "stored_score_inputs",
        }
        assert new_columns <= set(pop.POPULARITY_REPORT_COLUMNS)
        assert new_columns <= set(v2._COLUMNS)


class TestC7SingleConfidence:
    def _run(self, monkeypatch, *, discogs=False, mb=False, mb_quality="",
             **kwargs):
        import services.popularity.popularity_stats_service as pss
        from services.enrichment import single_detection_service as sds

        def fake_discogs(*args, **kwargs):
            return {
                "source": "discogs", "matched": discogs,
                "confidence": 1.0 if discogs else 0.0, "metadata": {},
            }

        def fake_mb(*args, **kwargs):
            metadata = {"match_quality": mb_quality} if mb and mb_quality else {}
            return {
                "source": "musicbrainz", "matched": mb,
                "confidence": 0.9 if mb else 0.0, "metadata": metadata,
            }

        monkeypatch.setattr(sds, "_detect_discogs", fake_discogs)
        monkeypatch.setattr(sds, "_detect_musicbrainz", fake_mb)
        monkeypatch.setattr(
            pss, "calculate_artist_stats",
            lambda conn, artist: (50.0, 10.0, [50] * 20),
        )
        monkeypatch.setattr(
            pss, "calculate_album_stats",
            lambda conn, artist, album: (50.0, 10.0, [50] * 5),
        )
        return sds.detect_single_for_track(
            title="Some Track", artist="Some Artist", album="Some Album",
            album_track_count=10, popularity=50.0, album_type="album",
            use_advanced_detection=True, persist_result=False,
            discogs_token="test-token", **kwargs,
        )

    def test_discogs_only_caps_at_medium(self, monkeypatch):
        result = self._run(monkeypatch, discogs=True)
        assert result["confidence"] == "medium"

    def test_exact_musicbrainz_single_is_high(self, monkeypatch):
        result = self._run(monkeypatch, mb=True, mb_quality="exact")
        assert result["confidence"] == "high"

    def test_chart_entry_is_high(self, monkeypatch):
        result = self._run(monkeypatch, chart_confirmed=True)
        assert result["confidence"] == "high"

    def test_popularity_marking_never_promotes_high(self):
        from services.popularity.scan_stage_runner import (
            _apply_popularity_marking_bump,
        )

        tracks = [{
            "track_id": "t1", "title": "Song", "popularity_marked": True,
            "is_single": True, "single_confidence": "medium",
            "single_sources": "",
        }]
        result = _apply_popularity_marking_bump(tracks)[0]
        assert result["single_confidence"] == "medium"


class TestC9Gate:
    def _seed(self, db_session):
        from sqlalchemy import text

        db_session.execute(text("DELETE FROM tracks"))
        db_session.execute(text("""
            INSERT INTO tracks (
                id, artist, album, album_artist, title, year,
                listenbrainz_listens, listenbrainz_users, stars,
                stars_reconciled, single_confidence, single_confidence_class,
                file_path
            ) VALUES (
                'c9', 'Artist', 'Album', 'Artist', 'Song', 2020,
                1000, 100, 3, TRUE, 'low', 'LOW', '/music/c9.flac'
            )
        """))
        db_session.commit()

    def _run(self, db_session, monkeypatch, **kwargs):
        from services.popularity.rating_v2 import service as svc
        from services.popularity.rating_v2.engine import RatingV2Result

        _ = self._seed(db_session)

        def _proposals(rows, cfg):
            return {
                row["track_id"]: RatingV2Result(
                    track_id=row["track_id"],
                    stars=5,
                    base_star=5,
                    rating_confidence=0.99,
                    rating_origin="v2",
                    coverage_fraction=0.60,
                    reason="BASE_CURVE",
                )
                for row in rows
            }

        monkeypatch.setattr(svc, "rate_library", _proposals)
        return svc.run_rating_v2(
            apply=False,
            config=_cfg(),
            **kwargs,
        )

    def test_legacy_low_single_low_coverage_delta_held(self, db_session, monkeypatch):
        result = self._run(db_session, monkeypatch)
        assert result["confidence_held"] == 1
        assert result["changed"] == 0

    def test_migration_override_bypasses_the_gate(self, db_session, monkeypatch):
        result = self._run(
            db_session, monkeypatch, migration_override=True
        )
        assert result["confidence_held"] == 0
        assert result["changed"] == 1

    def test_apply_persists_final_stars_origin_and_stored_inputs(self, db_session):
        from sqlalchemy import text
        from services.popularity.rating_v2.service import run_rating_v2

        db_session.execute(text("DELETE FROM tracks"))
        db_session.execute(text("""
            INSERT INTO tracks (
                id, artist, album, album_artist, title, year,
                listenbrainz_listens, listenbrainz_users, stars,
                stars_reconciled, single_confidence, stored_score_inputs,
                file_path
            ) VALUES (
                'persist', 'Artist', 'Album', 'Artist', 'Song', 2020,
                100000, 10000, 1, TRUE, 'low', '["lb", "age"]',
                '/music/p.flac'
            )
        """))
        db_session.commit()
        run_rating_v2(
            apply=True, write_file_tags=False, sync_navidrome=False,
            config=_cfg(),
        )
        row = db_session.execute(text(
            "SELECT stars, v2_final_stars, rating_origin, stored_score_inputs, "
            "v2_route_stars, album_class FROM tracks WHERE id='persist'"
        )).fetchone()
        assert row[0] == row[1] == 5
        assert row[2] == "v2"
        assert row[5] == "studio"
        assert row[3] and "lb" in str(row[3])


class TestC8CapOrdering:
    def _rows(self):
        studio, comp = [], []
        for i in range(6):
            artist = f"Artist {i}"
            title = f"Hit {i}"
            studio.append(_row(
                f"s{i}", artist=artist, album=f"Studio {i}", title=title,
                single_confidence="high",
                listenbrainz_listens=900_000 - i * 10_000,
                listenbrainz_users=90_000 - i * 1_000,
            ))
            comp.append(_row(
                f"c{i}", artist=artist, album="Greatest Hits 2020",
                album_artist=f"Label {i % 2}", title=title,
                musicbrainz_releasegroupid="rg-comp",
                is_compilation=1, single_confidence="high",
                listenbrainz_listens=10, listenbrainz_users=1,
            ))
        return studio + comp

    def test_album_caps_run_after_inheritance(self):
        from services.popularity.rating_v2.engine import upper_tier_max

        cfg = _cfg()
        results = rate_library(self._rows(), cfg)
        fives = [results[f"c{i}"] for i in range(6) if results[f"c{i}"].stars == 5]
        assert len(fives) <= upper_tier_max(6, cfg)
        assert any(r.rating_origin == "inherit" for r in results.values())

    def test_short_track_cap_runs_after_inheritance(self, monkeypatch):
        monkeypatch.setattr(
            "helpers.config_helpers.get_short_track_star_cap_config",
            lambda: {
                "enabled": True,
                "max_duration_seconds": 70.0,
                "max_stars": 2,
            },
        )
        rows = self._rows()
        for row in rows:
            if row["track_id"] == "c0":
                row["duration"] = 50.0
        results = rate_library(rows, _cfg())
        assert results["c0"].stars <= 2
        assert "SHORT_TRACK_CAP" in results["c0"].reason


class TestMusicBrainzReleaseTrackCount:
    def test_service_loader_reads_total_tracks_from_release_cache(self, db_session):
        from sqlalchemy import text
        from db.engine import get_engine
        from db.models import MusicbrainzRelease
        from services.popularity.rating_v2.service import load_rating_v2_rows

        MusicbrainzRelease.__table__.create(get_engine(), checkfirst=True)
        db_session.execute(text("DELETE FROM musicbrainz_releases"))
        db_session.execute(text("DELETE FROM tracks"))
        db_session.execute(text("""
            INSERT INTO musicbrainz_releases (
                id, release_id, release_title, artist, total_tracks
            ) VALUES (1, 'rel-c8', 'Partial Album', 'Artist', 25)
        """))
        for i in range(4):
            db_session.execute(text("""
                INSERT INTO tracks (
                    id, artist, album, album_artist, title, year,
                    musicbrainz_albumid, listenbrainz_listens,
                    listenbrainz_users, stars, file_path
                ) VALUES (
                    :id, 'Artist', 'Partial Album', 'Artist', :title, 2020,
                    'rel-c8', :listens, :users, 1, :path
                )
            """), {
                "id": f"p{i}", "title": f"Track {i}",
                "listens": 100_000 - i * 10_000,
                "users": 10_000 - i * 1_000,
                "path": f"/music/p{i}.flac",
            })
        db_session.commit()

        rows = load_rating_v2_rows()
        assert all(row.get("mb_release_total_tracks") == 25 for row in rows)
        results = rate_library(rows, _cfg())
        assert sum(1 for r in results.values() if r.stars == 5) <= 3


class TestHeldReportFilter:
    def test_collection_report_filters_low_confidence_holds(self, db_session):
        from sqlalchemy import text
        from services.popularity.popularity_report_service import (
            build_popularity_report,
        )

        db_session.execute(text("DELETE FROM tracks"))
        for rid, title, reason in (
            ("held", "Held Song", "REVIEW_LOW_CONFIDENCE"),
            ("ok", "Normal Song", ""),
        ):
            db_session.execute(text("""
                INSERT INTO tracks (
                    id, artist, album, album_artist, title, year, stars,
                    v2_stars, v2_final_stars, v2_demotion_reason,
                    rating_origin, file_path
                ) VALUES (
                    :id, 'Artist', 'Album', 'Artist', :title, 2020, 3,
                    3, 3, :reason, 'v2', :path
                )
            """), {"id": rid, "title": title, "reason": reason,
                   "path": f"/music/{rid}.flac"})
        db_session.commit()
        report = build_popularity_report(only_review_low_confidence=True)
        assert "Held Song" in report
        assert "Normal Song" not in report
