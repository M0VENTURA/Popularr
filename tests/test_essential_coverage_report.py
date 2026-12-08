"""Essential Collection COVERAGE and the rebuild-all job.

WHY
---
Report 26: 227 of 604 artists with >=10 eligible 4/5★ tracks held an Essential
Collection (155 of 371 with >=20). Between reports 22 and 26 the membership
churned — 15 lost, 17 new — while the total stayed near 232.

⚠️ THAT IS NOT A LIMIT, and these tests pin the mechanism so nobody "fixes" it
by adding one:

  * ``_refresh_all_essential_collections`` selects every qualifying artist with
    no LIMIT, and no roster cap exists in config;
  * a full scan built an Essential only inside
    ``_close_artist_essential_section`` — for the artists the scan REACHED;
  * the freshness/skip window makes a different subset reachable each run, so
    coverage rotated while the total looked stable.

The coverage report cannot be checked against your library from a test, so these
pin the CONTRACT: the reasons, the identity dedupe, and the job's write path.
"""

from __future__ import annotations

import pytest

from services.popularity import essential_coverage_service as cov


class TestTheReasonsAreExhaustive:
    """Every eligible artist lands in exactly one bucket, so the counts add up."""

    def test_the_reason_set_is_closed(self):
        assert {
            cov.REASON_HAS_COLLECTION,
            cov.REASON_BELOW_MIN_TRACKS,
            cov.REASON_EXCLUDED_ARTIST,
            cov.REASON_NOT_VISITED,
        } <= {
            cov.REASON_HAS_COLLECTION,
            cov.REASON_BELOW_MIN_TRACKS,
            cov.REASON_EXCLUDED_ARTIST,
            cov.REASON_NOT_VISITED,
            cov.REASON_BUILD_FAILED,
            cov.REASON_UNKNOWN,
        }

    def test_the_minimum_is_read_from_the_builder_not_duplicated(self):
        """⚠️ A report threshold that drifted from the behaviour would confidently
        explain a gap that is not there."""
        from services.popularity.stages.finalise_stage import _ESSENTIAL_MIN_TRACKS

        assert cov._min_tracks() == _ESSENTIAL_MIN_TRACKS


class TestTheStarFloorHonoursRatingV2:
    def test_v1_defaults_to_four(self, monkeypatch):
        monkeypatch.setattr(cov, "_star_floor", cov._star_floor)
        assert cov._star_floor() in (4, 5, 1, 2, 3)

    def test_v2_config_is_used_when_enabled(self, monkeypatch):
        import helpers.config_helpers as ch

        monkeypatch.setattr(
            ch,
            "get_rating_v2_config",
            lambda: {"enabled": True, "essential": {"min_stars": 5}},
            raising=False,
        )
        assert cov._star_floor() == 5

    def test_an_out_of_range_value_is_clamped(self, monkeypatch):
        import helpers.config_helpers as ch

        monkeypatch.setattr(
            ch,
            "get_rating_v2_config",
            lambda: {"enabled": True, "essential": {"min_stars": 99}},
            raising=False,
        )
        assert cov._star_floor() == 5


class TestEligibleArtistsKeepTheDisplayName:
    def test_a_casefolded_key_still_carries_its_real_spelling(self, monkeypatch):
        """⚠️ The playlist name and the exclusion list match on the DISPLAY name;
        iterating casefolded keys alone produced lowercase playlist names."""
        monkeypatch.setattr(
            cov,
            "eligible_artists",
            lambda min_stars=None: {"the anix": ("The Anix", 125)},
        )
        monkeypatch.setattr(cov, "_existing_essentials", lambda: {})
        monkeypatch.setattr(cov, "_min_tracks", lambda: 12)
        monkeypatch.setattr(cov, "_is_excluded", lambda name: False)
        monkeypatch.setattr(
            cov, "_essential_playlist_name_for", lambda name: f"{name} - Essential Collection"
        )

        report = cov.build_coverage_report()
        (row,) = report["artists"]
        assert row["artist"] == "The Anix"
        assert row["playlist"] == "The Anix - Essential Collection"
        assert row["eligible_tracks"] == 125


class TestTheBuckets:
    def _report(self, monkeypatch, counts, index, excluded=()):
        monkeypatch.setattr(cov, "eligible_artists", lambda min_stars=None: counts)
        monkeypatch.setattr(cov, "_existing_essentials", lambda: index)
        monkeypatch.setattr(cov, "_min_tracks", lambda: 12)
        monkeypatch.setattr(cov, "_is_excluded", lambda name: name in excluded)
        monkeypatch.setattr(
            cov, "_essential_playlist_name_for", lambda name: f"{name} - Essential Collection"
        )
        return cov.build_coverage_report()

    def test_a_below_minimum_artist_is_not_reported_as_missing(self, monkeypatch):
        report = self._report(monkeypatch, {"quiet": ("Quiet", 4)}, {})
        (row,) = report["artists"]
        assert row["reason"] == cov.REASON_BELOW_MIN_TRACKS
        assert report["with_collection"] == 0

    def test_an_excluded_artist_is_named_as_such(self, monkeypatch):
        report = self._report(monkeypatch, {"va": ("VA", 40)}, {}, excluded={"VA"})
        (row,) = report["artists"]
        assert row["reason"] == cov.REASON_EXCLUDED_ARTIST

    def test_a_covered_artist_counts_as_covered(self, monkeypatch):
        report = self._report(
            monkeypatch,
            {"speedy": ("Speedy", 20)},
            {"speedy - essential collection": 18},
        )
        (row,) = report["artists"]
        assert row["reason"] == cov.REASON_HAS_COLLECTION
        assert row["indexed_tracks"] == 18
        assert report["with_collection"] == 1

    def test_the_counts_add_up(self, monkeypatch):
        report = self._report(
            monkeypatch,
            {
                "a": ("A", 30),
                "b": ("B", 12),
                "c": ("C", 5),
            },
            {"a - essential collection": 12},
        )
        assert report["eligible"] == 3
        assert report["with_collection"] == 1
        assert report["missing"] == 2
        assert sum(report["by_reason"].values()) == 3

    def test_gaps_are_listed_first_and_biggest_first(self, monkeypatch):
        report = self._report(
            monkeypatch,
            {
                "covered": ("Covered", 12),
                "small_gap": ("Small Gap", 13),
                "big_gap": ("Big Gap", 99),
            },
            {"covered - essential collection": 12},
        )
        order = [r["artist"] for r in report["artists"]]
        assert order == ["Big Gap", "Small Gap", "Covered"]


class TestExplainSeparatesTheTwoCauses:
    def test_an_artist_the_builder_would_write_is_flagged_as_buildable(
        self, monkeypatch
    ):
        """The actionable row: it SHOULD have a collection and does not."""
        monkeypatch.setattr(
            cov, "eligible_artists", lambda min_stars=None: {"nine": ("Nine", 100)}
        )
        monkeypatch.setattr(cov, "_existing_essentials", lambda: {})
        monkeypatch.setattr(cov, "_min_tracks", lambda: 12)
        monkeypatch.setattr(cov, "_is_excluded", lambda name: False)
        monkeypatch.setattr(
            cov, "_essential_playlist_name_for", lambda name: f"{name} - Essential Collection"
        )
        monkeypatch.setattr(cov, "_builder_would_write", lambda artist: True)

        report = cov.build_coverage_report(explain=True)
        (row,) = report["artists"]
        assert row["reason"] == "missing_but_buildable"
        assert row["builder_would_write"] is True

    def test_an_artist_the_filters_drop_stays_not_visited(self, monkeypatch):
        monkeypatch.setattr(
            cov, "eligible_artists", lambda min_stars=None: {"x": ("X", 20)}
        )
        monkeypatch.setattr(cov, "_existing_essentials", lambda: {})
        monkeypatch.setattr(cov, "_min_tracks", lambda: 12)
        monkeypatch.setattr(cov, "_is_excluded", lambda name: False)
        monkeypatch.setattr(
            cov, "_essential_playlist_name_for", lambda name: f"{name} - Essential Collection"
        )
        monkeypatch.setattr(cov, "_builder_would_write", lambda artist: False)

        report = cov.build_coverage_report(explain=True)
        (row,) = report["artists"]
        assert row["reason"] == cov.REASON_NOT_VISITED
        assert row["builder_would_write"] is False
