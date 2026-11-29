"""The Activity page's tabs, and the "Recheck all" auto-save.

1. The page used to STACK three feeds, which made a very long page where the
   third section was several screens down. They are now tabs with the count on
   each label, and the tab is restored from the URL hash.

2. Albums in "Needs Review" that were stashed before the auto-save rules existed
   can be rechecked: clean ones are saved, and only genuine problems stay.
"""

from __future__ import annotations

import pytest

from services.metadata.recheck_service import (
    ALBUM_FIELD_COLUMNS,
    _IDENTITY_COLUMNS,
    assess_proposal,
)


def _proposal(*, missing=0, extra=0, total=None, success=True):
    if total is None:
        total = max(missing, 1) + 10
    return {
        "success": success,
        "error": "" if success else "boom",
        "counts": {"total_tracks": total},
        "missing": [{"mb_track_number": i} for i in range(missing)],
        "extra": [{"library_track_id": f"x{i}"} for i in range(extra)],
    }


class TestACleanAlbumIsSaved:
    def test_a_perfect_match_is_clean(self) -> None:
        clean, reason = assess_proposal(_proposal(missing=0, extra=0))
        assert clean is True
        assert reason == ""

    def test_one_stray_file_is_tolerated(self) -> None:
        """A bonus file MusicBrainz did not list must not block a save."""
        clean, _ = assess_proposal(_proposal(extra=1))
        assert clean is True

    def test_one_missing_bonus_track_is_tolerated(self) -> None:
        clean, _ = assess_proposal(_proposal(missing=1, total=12))
        assert clean is True

    def test_two_missing_tracks_are_tolerated(self) -> None:
        clean, _ = assess_proposal(_proposal(missing=2, total=14))
        assert clean is True


class TestAMajorIssueStaysInTheQueue:
    def test_several_extra_tracks_means_a_different_edition(self) -> None:
        clean, reason = assess_proposal(_proposal(extra=4, total=12))
        assert clean is False
        assert "different edition" in reason

    def test_a_large_fraction_missing_stays(self) -> None:
        """A quarter of a 12-track album absent is not a metadata problem."""
        clean, reason = assess_proposal(_proposal(missing=4, total=12))
        assert clean is False
        assert "missing" in reason

    def test_many_missing_tracks_stay_even_on_a_small_album(self) -> None:
        """A fraction alone would round a third of a 5-track album away."""
        clean, reason = assess_proposal(_proposal(missing=5, total=8))
        assert clean is False
        assert "missing" in reason

    def test_a_failed_comparison_is_not_clean(self) -> None:
        clean, reason = assess_proposal(_proposal(success=False))
        assert clean is False
        assert "boom" in reason

    def test_an_empty_proposal_is_not_clean(self) -> None:
        clean, _ = assess_proposal({})
        assert clean is False


class TestTheThresholdBoundaries:
    @pytest.mark.parametrize(
        "missing,total,want",
        [
            (2, 12, True),    # within the tolerance
            (3, 12, False),   # exactly 25% — a quarter is a lot
            (4, 12, False),   # over the fraction limit
            (3, 40, True),    # 7.5%, small absolute count, small fraction
            (5, 40, False),   # over the absolute cap
            (0, 3, True),
        ],
    )
    def test_the_missing_rule(self, missing, total, want) -> None:
        clean, _ = assess_proposal(_proposal(missing=missing, total=total))
        assert clean is want


class TestTheWritePathCannotRepointIdentity:
    @pytest.mark.parametrize(
        "column",
        [
            "musicbrainz_albumid",
            "musicbrainz_album_mbid",
            "musicbrainz_releasegroupid",
            "musicbrainz_albumartistid",
            "musicbrainz_artistid",
        ],
    )
    def test_identity_columns_are_excluded(self, column: str) -> None:
        assert column in _IDENTITY_COLUMNS, (
            f"{column} must never be written by a recheck — it is set by the "
            "explicit match/merge actions, not by 'this field differs'"
        )
        assert column not in ALBUM_FIELD_COLUMNS.values()

    def test_every_mapped_column_is_a_real_tracks_column(self) -> None:
        from db.models import Track

        columns = {c.name for c in Track.__table__.columns}
        for field, column in ALBUM_FIELD_COLUMNS.items():
            assert column in columns, f"{field} maps to {column!r}, not a column"

    def test_the_map_matches_the_route_that_writes_it(self) -> None:
        """Two maps, one meaning — they must not drift."""
        import routes.musicbrainz_routes as mbr

        assert ALBUM_FIELD_COLUMNS == mbr._MB_ALBUM_FIELD_COLUMNS, (
            "the recheck's album-field map and the selected-track map describe "
            "the same fields; a divergence means one path writes a column the "
            "other does not"
        )


class TestTheActivityPageUsesTabs:
    @pytest.fixture()
    def template(self) -> str:
        with open(
            r"C:\Github\Popularr\test_site\templates\Pages\activity.html",
            encoding="utf-8",
        ) as handle:
            return handle.read()

    def test_the_three_feeds_are_tab_panes(self, template: str) -> None:
        for pane in ("activityRecentPane", "activityScansPane", "activityReviewPane"):
            assert f'id="{pane}"' in template, f"{pane} must be a tab pane"
            assert "tab-pane" in template

    def test_the_tabs_are_a_real_tablist(self, template: str) -> None:
        assert 'id="activityTabs"' in template
        assert 'role="tablist"' in template
        assert template.count('data-bs-toggle="pill"') == 3

    def test_each_tab_carries_its_count(self, template: str) -> None:
        for count_id in (
            "activityRecentCount", "activityScansCount", "activityReviewCount",
        ):
            assert f'id="{count_id}"' in template

    def test_the_recheck_button_exists(self, template: str) -> None:
        assert 'id="activityRecheckBtn"' in template

    def test_the_containers_the_script_needs_are_present(self, template: str) -> None:
        """The script writes into these by id; renaming one breaks it silently."""
        for container in ("activity-scans-body", "activity-review-body"):
            assert f'id="{container}"' in template


class TestTheRecheckRoute:
    def test_the_route_offloads_to_a_thread(self) -> None:
        """CONTROL: it does network + DB work per album."""
        import inspect

        from routes import metadata as metadata_routes

        source = inspect.getsource(metadata_routes.api_recheck_pending)
        assert "asyncio.to_thread" in source, (
            "the recheck must not run on the event loop"
        )
        assert "recheck_pending_albums" in source
