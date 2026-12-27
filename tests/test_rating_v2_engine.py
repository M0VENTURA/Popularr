"""Pure-rule tests for Star Rating Engine V2."""

from __future__ import annotations

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import (
    album_strength,
    album_tier,
    base_curve_star,
    canonical_title,
    choose_canonical,
    lb_signal,
    percentile_rank,
    rate_library,
    upper_tier_max,
)


def _row(
    rid: str,
    *,
    artist: str = "Artist",
    album: str = "Album",
    title: str | None = None,
    listens: int = 1000,
    users: int = 100,
    stars: int = 3,
    **kw,
):
    return {
        "id": rid,
        "track_id": rid,
        "artist": artist,
        "album_artist": kw.pop("album_artist", artist),
        "album": album,
        "title": title or f"Song {rid}",
        "year": kw.pop("year", 2020),
        "releasedate": kw.pop("releasedate", ""),
        "listenbrainz_listens": listens,
        "listenbrainz_users": users,
        "stars": stars,
        **kw,
    }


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


class TestSignal:
    def test_missing_lb_is_unknown_not_zero(self):
        assert lb_signal({"listenbrainz_listens": 0, "listenbrainz_users": 0}) is None
        assert lb_signal({"listenbrainz_listens": 10, "listenbrainz_users": 0}) is not None

    def test_weights_and_log_transform(self):
        expected = 0.70 * __import__("math").log1p(1000) + 0.30 * __import__("math").log1p(100)
        assert abs(lb_signal({"listenbrainz_listens": 1000, "listenbrainz_users": 100}) - expected) < 1e-9

    def test_percentile_means_top_fraction(self):
        population = [1.0, 2.0, 3.0, 4.0]
        assert percentile_rank(4.0, population) == 1.0
        assert percentile_rank(2.0, population) == 0.5
        assert percentile_rank(0.0, population) == 0.0


class TestCanonical:
    def test_remaster_is_stripped_but_live_is_not(self):
        assert canonical_title("Song (Remastered 2011)") == "song"
        assert canonical_title("Song (Live)") != "song"
        assert canonical_title("Song (Live)") == canonical_title("Song (Live)")

    def test_studio_copy_beats_compilation_copy(self):
        studio = _row("1", stars=4)
        comp = _row("2", is_compilation=1, stars=5)
        assert choose_canonical([comp, studio])["id"] == "1"


class TestCurve:
    def test_base_curve_boundaries(self):
        cfg = _cfg()
        assert base_curve_star(0.80, cfg) == 5
        assert base_curve_star(0.65, cfg) == 4
        assert base_curve_star(0.35, cfg) == 3
        assert base_curve_star(0.12, cfg) == 2
        assert base_curve_star(0.119, cfg) == 1

    def test_upper_tier_bands(self):
        cfg = _cfg()
        assert upper_tier_max(4, cfg) == 2
        assert upper_tier_max(7, cfg) == 3
        assert upper_tier_max(10, cfg) == 5
        assert upper_tier_max(21, cfg) == 8
        assert upper_tier_max(30, cfg) == 10

    def test_album_strength_uses_strongest_half(self):
        rows = [_row(str(i)) for i in range(4)]
        signals = {"0": 10.0, "1": 8.0, "2": 2.0, "3": 0.0}
        assert album_strength(rows, signals) == 9.0

    def test_album_tier_thresholds(self):
        cfg = _cfg()
        assert album_tier(8.0, 10.0, cfg) == "peak"
        assert album_tier(4.0, 10.0, cfg) == "solid"
        assert album_tier(2.0, 10.0, cfg) == "minor"
        assert album_tier(1.0, 10.0, cfg) == "weak"


class TestRateLibrary:
    def test_catalogue_standout_earns_five(self):
        rows = [
            _row("1", listens=100_000, users=10_000),
            _row("2", listens=1_000, users=100),
            _row("3", listens=100, users=10),
        ]
        results = rate_library(rows, _cfg())
        assert results["1"].stars == 5
        assert "CATALOGUE_STANDOUT" in results["1"].reason

    def test_live_copy_with_collab_credit_does_not_erase_catalogue_percentile(self):
        """A different track-artist credit must not overwrite the studio copy.

        S&M2 tracks are credited to "Metallica & San Francisco Symphony" while
        album_artist is "Metallica" and their titles carry no "(Live)" marker.
        Grouping canonical rows by (catalogue artist, title) before choosing one
        keeps the studio track as the canonical row instead of letting the live
        copy's low listen count overwrite its catalogue percentile.
        """
        rows = [
            _row("studio", artist="Metallica", album="Master of Puppets",
                 title="Master of Puppets", listens=2_000_000, users=100_000, stars=0,
                 recording_mbid="rec-studio"),
            _row("studio2", artist="Metallica", album="Master of Puppets",
                 title="Welcome Home", listens=1_000_000, users=80_000, stars=0,
                 recording_mbid="rec-studio2"),
            _row("studio3", artist="Metallica", album="Master of Puppets",
                 title="Battery", listens=800_000, users=70_000, stars=0,
                 recording_mbid="rec-studio3"),
            _row("live", artist="Metallica & San Francisco Symphony",
                 album="S&M2", album_artist="Metallica",
                 title="Master of Puppets", listens=400, users=50, stars=0,
                 is_live=1, year=2020, recording_mbid="rec-live"),
        ]
        results = rate_library(rows, _cfg())
        assert results["studio"].catalogue_percentile == 1.0
        assert results["live"].catalogue_percentile == 1.0
        assert results["studio"].stars == 5

    def test_missing_lb_preserves_existing_stars(self):
        rows = [
            _row("1", listens=0, users=0, stars=4),
            _row("2", listens=1000, users=100),
            _row("3", listens=500, users=50),
        ]
        results = rate_library(rows, _cfg())
        assert results["1"].stars == 4
        assert results["1"].diagnostic == "NO_LB_DATA"

    def test_low_coverage_preserves_existing_stars(self):
        rows = [
            _row("1", listens=1000, users=100, stars=5),
            _row("2", listens=0, users=0, stars=2),
            _row("3", listens=0, users=0, stars=2),
        ]
        cfg = _cfg(coverage={"artist_min": 0.70, "album_min": 0.70, "album_tracks_min": 3})
        results = rate_library(rows, cfg)
        assert results["1"].stars == 5
        assert results["1"].diagnostic == "LOW_LB_COVERAGE"

    def test_four_star_requires_catalogue_and_album(self):
        # Six tracks: strong catalogue track whose album position is weak.
        rows = [
            _row("1", listens=100_000, users=10_000),
            _row("2", listens=50_000, users=5_000),
            _row("3", listens=10_000, users=1_000),
            _row("4", listens=5_000, users=500),
            _row("5", listens=1_000, users=100),
            _row("6", listens=100, users=10),
        ]
        results = rate_library(rows, _cfg())
        assert results["1"].five_star_slot_rank is not None
        # The bottom track cannot be 4★ without both dimensions.
        assert results["6"].stars <= 3

    def test_high_single_floor_survives_album_caps(self):
        rows = [
            _row("low", listens=100, users=10, single_confidence="high", title="Single"),
            _row("1", listens=100_000, users=10_000, title="One"),
            _row("2", listens=80_000, users=8_000, title="Two"),
            _row("3", listens=60_000, users=6_000, title="Three"),
            _row("4", listens=40_000, users=4_000, title="Four"),
            _row("5", listens=20_000, users=2_000, title="Five"),
        ]
        result = rate_library(rows, _cfg())["low"]
        assert result.stars >= 4
        assert "HIGH_SINGLE_FLOOR" in result.reason

    def test_live_penalty_applies_to_a_rendition_with_a_studio_counterpart(self):
        rows = [
            _row("studio", title="Song", listens=100_000, users=10_000),
            _row(
                "1", title="Song (Live)", listens=100_000, users=10_000,
                is_live=1, recording_mbid="live-1",
            ),
            _row("2", listens=5_000, users=500),
            _row("3", listens=100, users=10),
        ]
        results = rate_library(rows, _cfg())
        assert results["1"].stars <= 4
        assert "LIVE_PENALTY" in results["1"].reason

    def test_live_only_original_is_still_hard_capped_at_four(self):
        """A genuine live recording never exceeds the live maximum.

        Earlier this case was exempted as a "live-only original". That exemption
        let confirmed live renditions finish at 5★ (LIVE_CANONICAL bypassing the
        final ceiling). The live maximum is now a hard cap applied AFTER every
        promotion/inheritance, so a live-only original tops out at 4★.
        """
        rows = [
            _row(
                "original", title="No Leaf Clover (Live)", is_live=1,
                listens=551_817, users=30_000, recording_mbid="live-original",
                stars=1,
            ),
            _row("other", title="Other", listens=1000, users=100),
        ]
        result = rate_library(rows, _cfg())["original"]
        assert result.stars == 4
        assert "LIVE_CAP_FINAL" in result.reason
        # Decision 3: the canonical-live exemption is disabled, so the penalty
        # runs before the final hard cap.
        assert "LIVE_PENALTY" in result.reason

    def test_live_collision_without_mbid_is_not_used(self):
        rows = [
            _row("studio", title="Song", listens=50_000, users=5_000),
            _row("live", title="Song (Live)", is_live=1, listens=50_000, users=5_000, stars=5),
            _row("other", title="Other", listens=1000, users=100),
        ]
        results = rate_library(rows, _cfg())
        # A preserved LIVE row is still capped at 4★; the collision preserves
        # its pre-cap evidence, not a live 5★.
        assert results["live"].stars == 4
        assert results["live"].diagnostic == "LB_VERSION_COLLISION"

    def test_va_compilation_uses_its_own_absolute_score_not_the_canonical_rating(self):
        rows = [
            _row("studio", title="Song", album="Studio", listens=100_000, users=10_000, stars=5),
            _row("comp", title="Song", album="Greatest Hits", album_artist="Various Artists",
                 artist="Artist", is_compilation=1, listens=100, users=10, stars=1),
        ]
        results = rate_library(rows, _cfg())
        comp = results["comp"]
        assert comp.va_mode
        assert comp.stars != results["studio"].stars
        assert "VA_ABSOLUTE" in comp.reason
        assert comp.album_percentile is None

    def test_fill_slots_can_opt_into_using_unused_five_star_slots(self):
        rows = [
            _row("1", listens=100_000, users=10_000),
            _row("2", listens=80_000, users=8_000),
            _row("3", listens=60_000, users=6_000),
            _row("4", listens=40_000, users=4_000),
            _row("5", listens=20_000, users=2_000),
            _row("6", listens=1_000, users=100),
        ]
        no_fill = _cfg(five_star={
            "fill_slots": False,
            "catalogue_standout_min": 0.99,
            "album_standout_album_min": 0.99,
        })
        filled = _cfg(five_star={
            "fill_slots": True,
            "catalogue_standout_min": 0.99,
            "album_standout_album_min": 0.99,
        })
        base = rate_library(rows, no_fill)
        with_fill = rate_library(rows, filled)
        assert sum(1 for result in base.values() if result.stars == 5) == 1
        assert sum(1 for result in with_fill.values() if result.stars == 5) >= 2
        assert any("FIVE_STAR_FILL" in result.reason for result in with_fill.values())

    def test_non_version_sensitive_matching_disables_the_collision_guard(self):
        rows = [
            _row("studio", title="Song", listens=50_000, users=5_000),
            _row("live", title="Song (Live)", is_live=1, listens=50_000, users=5_000, stars=5),
            _row("other", title="Other", listens=1000, users=100),
        ]
        cfg = _cfg(live={"version_sensitive_matching": False})
        results = rate_library(rows, cfg)
        assert results["live"].diagnostic != "LB_VERSION_COLLISION"

    def test_catalogue_artist_override_can_use_album_artist(self):
        from services.popularity.rating_v2.engine import catalogue_artist

        row = _row("1", artist="Track Artist", album_artist="Album Artist")
        assert catalogue_artist(row, _cfg()) == "Album Artist"
        comp = _row(
            "2", artist="Track Artist", album_artist="Album Artist",
            is_compilation=1,
        )
        assert catalogue_artist(comp, _cfg()) == "Track Artist"
        cfg = _cfg(compilations={"actual_track_artist_catalogue": False})
        assert catalogue_artist(comp, cfg) == "Album Artist"

    def test_featured_guest_does_not_create_a_separate_catalogue(self):
        from services.popularity.rating_v2.engine import catalogue_artist

        first = _row(
            "1", artist="Ibaraki feat. Nergal", album_artist="Ibaraki",
            album="Rashomon",
        )
        second = _row(
            "2", artist="Ibaraki feat. Ihsahn", album_artist="Ibaraki",
            album="Rashomon",
        )
        assert catalogue_artist(first, _cfg()) == "Ibaraki"
        assert catalogue_artist(second, _cfg()) == "Ibaraki"

    def test_featured_guest_on_a_va_compilation_uses_the_primary_artist(self):
        from services.popularity.rating_v2.engine import catalogue_artist

        row = _row(
            "1", artist="Eminem feat. Ed Sheeran", album_artist="Various Artists",
            album="Compilation",
        )
        assert catalogue_artist(row, _cfg()) == "Eminem"

    def test_a_va_album_never_uses_various_artists_as_the_catalogue(self):
        from services.popularity.rating_v2.engine import catalogue_artist

        row = _row(
            "1",
            artist="Michael Franti & Spearhead",
            album_artist="Various Artists",
        )
        cfg = _cfg(compilations={"actual_track_artist_catalogue": False})
        assert catalogue_artist(row, cfg) == "Michael Franti & Spearhead"

    def test_hysteresis_runs_before_album_caps(self, monkeypatch):
        from services.popularity.rating_v2 import engine

        monkeypatch.setattr(
            engine,
            "hysteresis_stars",
            lambda previous, proposed, cat, cfg, previous_engine_version=None: (
                5 if previous == 5 else proposed
            ),
        )
        rows = [
            _row(
                str(i),
                listens=100_000 - i * 5_000,
                users=10_000 - i * 500,
                stars=5,
                rating_engine_version=2,
            )
            for i in range(10)
        ]
        cfg = _cfg()
        results = rate_library(rows, cfg)
        five = sum(1 for result in results.values() if result.stars == 5)
        assert five <= 4, "album caps must remain the final authority"
        assert any("FIVE_STAR_CAP" in result.reason for result in results.values())

    def test_duplicate_canonical_copies_share_one_cap_slot(self):
        rows = [
            _row("hit", album="LP", title="Hit", listens=900_000, users=90_000),
            _row("hit-copy", album="LP", title="Hit", listens=900_000, users=90_000),
            _row("two", album="LP", title="Two", listens=500_000, users=50_000),
            _row("three", album="LP", title="Three", listens=300_000, users=30_000),
            _row("four", album="LP", title="Four", listens=100_000, users=10_000),
            _row("five", album="LP", title="Five", listens=50_000, users=5_000),
        ]
        results = rate_library(rows, _cfg())
        core = [result for result in results.values() if result.is_core_track]
        assert sum(1 for result in core if result.canonical_song_id == results["hit"].canonical_song_id) == 1
        assert results["hit-copy"].stars == results["hit"].stars

    def test_preserved_rows_keep_the_album_tier(self):
        rows = [
            _row("1", listens=0, users=0, stars=4),
            _row("2", listens=0, users=0, stars=4),
            _row("3", listens=0, users=0, stars=4),
        ]
        results = rate_library(rows, _cfg())
        assert all(result.preserved for result in results.values())
        assert all(result.album_tier for result in results.values())

    def test_upper_tier_cap_demotes_extra_fours(self):
        # 5-track album: cap is 2, but three tracks clear the 4★ percentiles.
        rows = [
            _row("1", listens=100_000, users=10_000),
            _row("2", listens=80_000, users=8_000),
            _row("3", listens=60_000, users=6_000),
            _row("4", listens=40_000, users=4_000),
            _row("5", listens=20_000, users=2_000),
        ]
        cfg = _cfg(upper_tier_limits={"single_exceptions": 0})
        results = rate_library(rows, cfg)
        upper = sum(1 for result in results.values() if result.stars >= 4)
        assert upper <= 2
        assert any("UPPER_TIER_CAP" in result.reason for result in results.values())


class TestVariousArtistsAbsoluteMode:
    def _va(self, rid="va", **kw):
        return _row(
            rid,
            artist=kw.pop("artist", "Hilltop Hoods"),
            album="Triple J's Hottest 100",
            album_artist="Various Artists",
            title=kw.pop("title", f"Song {rid}"),
            **kw,
        )

    def test_va_tracks_are_not_capped_by_album_slots(self):
        rows = [
            self._va(
                f"va{i}",
                artist=f"Artist {i}",
                title=f"Hit {i}",
                listens=500_000 - i,
                users=50_000 - i,
                single_confidence="high",
            )
            for i in range(10)
        ]
        results = rate_library(rows, _cfg())
        # Album slots never cap a VA track (they have no album context), and the
        # absolute-rating path never drops a track below 4★. The lowest-ranked
        # single now holds at 4★ because its absolute score is below the data
        # sanity floor (HIGH_SINGLE_UNVERIFIED) rather than being promoted to 5★.
        assert all(r.va_mode for r in results.values())
        assert all(r.album_percentile is None for r in results.values())
        assert all(r.stars >= 4 for r in results.values())
        assert any(r.stars == 5 for r in results.values())
        assert any("HIGH_SINGLE_UNVERIFIED" in r.reason for r in results.values())

    def test_medium_single_is_exactly_four_even_with_top_score(self):
        results = rate_library(
            [self._va(listens=900_000, users=90_000, single_confidence="medium")],
            _cfg(),
        )
        result = results["va"]
        assert result.absolute_popularity == 100.0
        assert result.stars == 4
        assert "VA_MEDIUM_SINGLE" in result.reason

    def test_high_single_can_reach_five_with_a_low_absolute_score(self):
        rows = [
            _row("big", artist="Big", listens=900_000, users=90_000),
            self._va(listens=50, users=5, single_confidence="high"),
        ]
        result = rate_library(rows, _cfg())["va"]
        assert result.absolute_popularity < 90
        assert result.stars == 5
        assert "VA_HIGH_SINGLE" in result.reason

    def test_missing_lb_is_preserved_not_ones(self):
        result = rate_library(
            [self._va(listens=0, users=0, stars=3)],
            _cfg(),
        )["va"]
        assert result.stars == 3
        assert result.preserved
        assert result.diagnostic == "NO_LB_DATA"

    def test_a_medium_single_without_lb_still_gets_its_stars(self):
        result = rate_library(
            [
                self._va(
                    listens=0,
                    users=0,
                    stars=0,
                    single_confidence="medium",
                )
            ],
            _cfg(),
        )["va"]
        assert result.stars == 4
        assert not result.preserved
        assert "VA_MEDIUM_SINGLE" in result.tokens

    def test_a_high_single_without_lb_is_held_at_four(self):
        result = rate_library(
            [
                self._va(
                    listens=0,
                    users=0,
                    stars=0,
                    single_confidence="high",
                )
            ],
            _cfg(),
        )["va"]
        assert result.stars == 4
        assert not result.preserved
        assert "HIGH_SINGLE_UNVERIFIED" in result.tokens

    def test_missing_lb_with_stored_score_gets_a_star(self):
        population = [
            _row(f"p{i}", artist=f"Artist {i}", raw_score=10 * (i + 1))
            for i in range(5)
        ]
        result = rate_library(
            population + [self._va(listens=0, users=0, stars=0, raw_score=40)],
            _cfg(),
        )["va"]
        assert not result.preserved
        assert result.stars >= 2
        assert any(token.startswith("VA_STORED_FALLBACK=") for token in result.tokens)

    def test_missing_lb_with_lastfm_listeners_gets_a_star(self):
        population = [
            _row(f"p{i}", artist=f"Artist {i}", lastfm_listeners=1_000 * (i + 1))
            for i in range(5)
        ]
        result = rate_library(
            population
            + [self._va(listens=0, users=0, stars=0, lastfm_listeners=3_000)],
            _cfg(),
        )["va"]
        assert not result.preserved
        assert result.stars >= 2
        assert any(token.startswith("VA_STORED_FALLBACK=") for token in result.tokens)

    def test_missing_lb_without_any_popularity_stays_preserved(self):
        result = rate_library(
            [self._va(listens=0, users=0, stars=0)],
            _cfg(),
        )["va"]
        assert result.stars == 0
        assert result.preserved
        assert result.diagnostic == "NO_LB_DATA"

    def test_missing_lb_keeps_an_existing_star_even_with_a_fallback_score(self):
        result = rate_library(
            [
                _row("p1", artist="A", raw_score=10),
                _row("p2", artist="B", raw_score=20),
                _row("p3", artist="C", raw_score=30),
                _row("p4", artist="D", raw_score=40),
                _row("p5", artist="E", raw_score=50),
                self._va(listens=0, users=0, stars=4, raw_score=30),
            ],
            _cfg(),
        )["va"]
        assert result.stars == 4
        assert result.preserved


class TestShortTrackCap:
    def _cap(self, monkeypatch):
        monkeypatch.setattr(
            "helpers.config_helpers.get_short_track_star_cap_config",
            lambda: {
                "enabled": True,
                "max_duration_seconds": 70.0,
                "max_stars": 2,
            },
        )

    def test_a_short_five_star_track_is_clamped(self, monkeypatch):
        self._cap(monkeypatch)
        result = rate_library(
            [_row("short", title="Skit", duration=50.0, stars=5)],
            _cfg(),
        )["short"]
        assert result.stars == 2
        assert "SHORT_TRACK_CAP" in result.tokens

    def test_the_threshold_itself_is_not_clamped(self, monkeypatch):
        self._cap(monkeypatch)
        result = rate_library(
            [_row("edge", title="Short Song", duration=70.0, stars=5)],
            _cfg(),
        )["edge"]
        assert result.stars >= 3

    def test_a_user_manual_rating_is_protected(self, monkeypatch):
        self._cap(monkeypatch)
        result = rate_library(
            [
                _row(
                    "manual",
                    title="Skit",
                    duration=50.0,
                    stars=5,
                    popularity_frozen=True,
                    rating_source="user",
                )
            ],
            _cfg(),
        )["manual"]
        assert result.stars == 5
        assert result.preserved
        assert "USER_MANUAL_RATING" in result.tokens


class TestUnratedCoverageFallback:
    def _sparse_cfg(self):
        return _cfg(
            coverage={
                "artist_min": 0.70,
                "album_min": 0.70,
                "album_tracks_min": 3,
                "minimum_catalogue_tracks": 8,
                "preserve_existing_below_coverage": True,
            }
        )

    def test_low_coverage_with_no_existing_star_gets_a_catalogue_fallback(self):
        rows = [
            _row("hit", artist="Artist", album="Sparse", listens=100_000, users=10_000, stars=0),
            _row("silent1", artist="Artist", album="Sparse", listens=0, users=0, stars=0),
            _row("silent2", artist="Artist", album="Sparse", listens=0, users=0, stars=0),
        ]
        result = rate_library(rows, self._sparse_cfg())["hit"]
        assert result.stars >= 2
        assert not result.preserved
        assert "UNRATED_CATALOGUE_FALLBACK" in result.tokens

    def test_a_short_album_is_rated_instead_of_preserved_blank(self):
        rows = [
            _row("single", artist="Solo", album="Single", listens=100_000, users=10_000, stars=0),
        ]
        result = rate_library(rows, self._sparse_cfg())["single"]
        assert result.stars >= 2
        assert not result.preserved

    def test_low_coverage_keeps_an_existing_star(self):
        rows = [
            _row("hit", artist="Artist", album="Sparse", listens=100_000, users=10_000, stars=2),
            _row("silent1", artist="Artist", album="Sparse", listens=0, users=0, stars=0),
            _row("silent2", artist="Artist", album="Sparse", listens=0, users=0, stars=0),
        ]
        result = rate_library(rows, self._sparse_cfg())["hit"]
        assert result.stars == 2
        assert result.preserved

    def test_no_lb_with_stored_score_gets_an_absolute_fallback(self):
        rows = [
            _row("hit", artist="Artist", album="Sparse", listens=0, users=0, stars=0, raw_score=90),
            _row("p1", artist="P1", raw_score=10),
            _row("p2", artist="P2", raw_score=20),
            _row("p3", artist="P3", raw_score=30),
            _row("p4", artist="P4", raw_score=40),
            _row("p5", artist="P5", raw_score=50),
        ]
        result = rate_library(rows, self._sparse_cfg())["hit"]
        assert result.stars >= 2
        assert result.stars <= 3, "a no-LB fallback may never exceed 3★"
        assert not result.preserved
        assert "UNRATED_ABSOLUTE_FALLBACK" in result.tokens
        assert "FALLBACK_NO_LB_CAP3" in result.tokens


class TestVersionCanonicalCap:
    def test_a_remix_never_outranks_its_canonical_version(self):
        rows = [
            _row("studio", title="Song", listens=10_000, users=1_000),
            _row(
                "remix", title="Song (Remix)", is_remix=1,
                listens=1_000_000, users=100_000,
            ),
            _row("other1", title="Other One", listens=50_000, users=5_000),
            _row("other2", title="Other Two", listens=5_000, users=500),
        ]
        results = rate_library(rows, _cfg())
        assert results["remix"].stars <= results["studio"].stars, (
            "a remix may never be rated above its studio canonical version"
        )

    def test_a_live_rendition_never_outranks_its_canonical_version(self):
        rows = [
            _row("studio", title="Song", listens=10_000, users=1_000),
            _row(
                "live", title="Song (Live)", is_live=1,
                listens=1_000_000, users=100_000,
            ),
            _row("other1", title="Other One", listens=50_000, users=5_000),
            _row("other2", title="Other Two", listens=5_000, users=500),
        ]
        results = rate_library(rows, _cfg())
        assert results["live"].stars <= results["studio"].stars


class TestSingleArtistCompilation:
    def test_high_catalogue_hits_are_not_limited_to_studio_slots(self):
        studio = [
            _row(f"s{i}", artist="Metallica", album="Studio", listens=100_000 - i * 4_000, users=10_000 - i * 400)
            for i in range(20)
        ]
        comp = [
            _row(
                f"c{i}",
                artist="Metallica",
                album="Garage Inc",
                album_artist="Metallica",
                is_compilation=1,
                title=f"Cover {i}",
                listens=900_000 - i * 10_000,
                users=90_000 - i * 1_000,
                single_confidence="low",
            )
            for i in range(6)
        ]
        results = rate_library(studio + comp, _cfg())
        covers = [results[f"c{i}"] for i in range(6)]
        assert all(r.single_artist_compilation for r in covers)
        assert all(r.stars == 5 for r in covers), (
            "a single-artist compilation's top catalogue tracks must not be "
            "limited by the studio album's three 5-star slots"
        )
        assert all(r.album_tier is None for r in covers)

    def test_mid_catalogue_compilation_track_is_four(self):
        studio = [
            _row(f"s{i}", artist="Metallica", album="Studio", listens=100_000 - i * 10_000, users=10_000 - i * 1_000)
            for i in range(8)
        ]
        comp = [
            _row(
                "c1", artist="Metallica", album="Garage Inc", album_artist="Metallica",
                is_compilation=1, title="Cover", listens=55_000, users=5_000,
            )
        ]
        result = rate_library(studio + comp, _cfg())["c1"]
        assert result.single_artist_compilation
        assert result.stars in (3, 4)
