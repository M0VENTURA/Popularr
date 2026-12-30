"""Pins the Rating V2 cutover fixes.

Each test names a defect from the V2 comparison review:

1. A single-artist compilation's 5★ must name whether the CANONICAL catalogue or
   a verified HIGH single earned it — a MEDIUM single may never be the reason.
2. Live recordings are hard-capped at ``live.max_stars`` (4) after every
   promotion/inheritance; ``LIVE_CANONICAL`` is not an escape hatch.
3. Genuine user ratings are preserved as ``USER_MANUAL_RATING``; legacy/automatic
   freezes are ``LEGACY_OVERRIDE`` and can be migrated once.
4. Every 5★ carries a non-blank route.
5. A VA "high" single below the absolute sanity floor holds at 4★.
"""

from __future__ import annotations

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import rate_library


def _row(rid, *, artist="Artist", album="Album", title=None, listens=1000,
         users=100, stars=3, **kw):
    return {
        "id": rid,
        "track_id": rid,
        "artist": artist,
        "album_artist": kw.pop("album_artist", artist),
        "album": album,
        "title": title or f"Song {rid}",
        "year": kw.pop("year", 2020),
        "releasedate": "",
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


def _studio(count=20, artist="Metallica"):
    return [
        _row(f"s{i}", artist=artist, album="Studio",
             listens=100_000 - i * 4_000, users=10_000 - i * 400)
        for i in range(count)
    ]


class TestSingleArtistCompilationRoute:
    def test_canonical_catalogue_five_names_the_canonical_route(self):
        comp = [
            _row(
                f"c{i}", artist="Metallica", album="Garage Inc",
                album_artist="Metallica", is_compilation=1, title=f"Cover {i}",
                listens=900_000 - i * 10_000, users=90_000 - i * 1_000,
                single_confidence="low",
            )
            for i in range(6)
        ]
        results = rate_library(_studio() + comp, _cfg())
        five_indices = [
            i for i in range(6) if results[f"c{i}"].stars == 5
        ]
        assert len(five_indices) == 3, (
            "C3 guard caps a 6-track single-artist compilation at 3 five-star results"
        )
        for i in five_indices:
            result = results[f"c{i}"]
            assert "SINGLE_ARTIST_COMPILATION_CANONICAL_5" in result.reason
            assert result.five_star_route == "SINGLE_ARTIST_COMPILATION_CANONICAL_5"
        assert all(results[f"c{i}"].stars == 4 for i in range(6) if i not in five_indices)

    def test_a_medium_single_never_reaches_five_on_its_own(self):
        studio = [
            _row(f"s{i}", artist="Metallica", album="Studio",
                 listens=100_000 - i * 10_000, users=10_000 - i * 1_000)
            for i in range(8)
        ]
        comp = [
            _row(
                "c1", artist="Metallica", album="Garage Inc",
                album_artist="Metallica", is_compilation=1, title="Cover",
                listens=55_000, users=5_000, single_confidence="medium",
            )
        ]
        result = rate_library(studio + comp, _cfg())["c1"]
        assert result.stars != 5
        assert "SINGLE_ARTIST_COMPILATION_5" not in result.reason


class TestLiveHardCap:
    def test_live_canonical_rendition_cannot_exceed_four(self):
        rows = [
            _row("studio", title="Song", listens=100_000, users=10_000),
            _row(
                "live", title="Song (Live)", is_live=1, listens=100_000,
                users=10_000, recording_mbid="live-1",
            ),
            _row("2", listens=5_000, users=500),
            _row("3", listens=100, users=10),
        ]
        result = rate_library(rows, _cfg())["live"]
        assert result.stars <= 4
        assert "LIVE_PENALTY" in result.reason
        assert not result.reason.endswith("LIVE_CAP_FINAL")

    def test_a_bare_live_word_in_a_studio_title_is_not_capped(self):
        rows = [
            _row("1", title="Live and Learn", listens=100_000, users=10_000,
                 recording_mbid="rec-1"),
            _row("2", listens=5_000, users=500),
            _row("3", listens=100, users=10),
        ]
        result = rate_library(rows, _cfg())["1"]
        assert result.stars == 5
        assert "LIVE_CAP_FINAL" not in result.reason


class TestManualVersusLegacy:
    def _rows(self):
        return [
            _row("u", popularity_frozen=True, single_confidence="user",
                 stars=5, listens=100_000, users=10_000),
            _row("l", popularity_frozen=True, stars=5,
                 listens=50_000, users=5_000),
            _row("n", listens=1_000, users=100),
            _row("m", listens=500, users=50),
        ]

    def test_a_user_rating_is_user_manual(self):
        result = rate_library(self._rows(), _cfg())["u"]
        assert result.preserved
        assert "USER_MANUAL_RATING" in result.reason
        assert "PRESERVED_USER" in result.tokens
        assert result.five_star_route == "PRESERVED_USER_MANUAL_RATING"

    def test_a_legacy_freeze_is_labelled_legacy_not_manual(self):
        result = rate_library(
            self._rows(), _cfg(legacy_frozen={"migrate": False})
        )["l"]
        assert result.preserved
        assert "LEGACY_OVERRIDE" in result.reason
        assert "PRESERVED_LEGACY" in result.tokens
        assert result.five_star_route == "PRESERVED_LEGACY_OVERRIDE"

    def test_the_migration_switch_recalculates_legacy_rows(self):
        results = rate_library(
            self._rows(), _cfg(legacy_frozen={"migrate": True})
        )
        assert not results["l"].preserved
        assert "LEGACY_FROZEN_MIGRATED" in results["l"].reason
        assert results["l"].diagnostic == "LEGACY_FROZEN_MIGRATED", (
            "a preview run must be able to count the rows it would migrate"
        )
        # A genuine user rating stays exempt even during migration.
        assert results["u"].preserved
        assert "USER_MANUAL_RATING" in results["u"].reason


class TestFiveStarRouteIsNeverBlank:
    def test_every_five_star_result_has_a_route(self):
        comp = [
            _row(
                f"c{i}", artist="Metallica", album="Garage Inc",
                album_artist="Metallica", is_compilation=1, title=f"Cover {i}",
                listens=900_000 - i * 10_000, users=90_000 - i * 1_000,
            )
            for i in range(3)
        ]
        va = [
            _row("va", artist="Hilltop Hoods", album="Triple J's Hottest 100",
                 album_artist="Various Artists", listens=900_000, users=90_000,
                 single_confidence="high")
        ]
        rows = _studio() + comp + va + [
            _row("frozen", popularity_frozen=True, stars=5,
                 listens=100_000, users=10_000)
        ]
        results = rate_library(rows, _cfg())
        fives = [r for r in results.values() if r.stars == 5]
        assert fives, "precondition: some 5★ result exists"
        assert all(r.five_star_route for r in fives)


class TestVaHighSingleSanityGate:
    def test_high_single_below_the_absolute_floor_holds_at_four(self):
        # Nine strong tracks push the VA track's absolute score below 15.
        big = [
            _row(f"b{i}", artist=f"Big {i}", listens=900_000 - i, users=90_000 - i)
            for i in range(9)
        ]
        va = _row(
            "va", artist="Teenage Mutant Ninja Turtles",
            album="Triple J's Hottest 100", album_artist="Various Artists",
            listens=20, users=2, single_confidence="high",
        )
        result = rate_library(big + [va], _cfg())["va"]
        assert result.absolute_popularity < 15
        assert result.stars == 4
        assert "HIGH_SINGLE_UNVERIFIED" in result.reason
        assert "VA_HIGH_SINGLE" not in result.reason

    def test_high_single_above_the_floor_reaches_five(self):
        rows = [
            _row("big", artist="Big", listens=900_000, users=90_000),
            _row("va", artist="Hilltop Hoods", album="Triple J's Hottest 100",
                 album_artist="Various Artists", listens=50, users=5,
                 single_confidence="high"),
        ]
        result = rate_library(rows, _cfg())["va"]
        assert result.absolute_popularity >= 15
        assert result.stars == 5
        assert result.five_star_route == "VA_HIGH_SINGLE"
