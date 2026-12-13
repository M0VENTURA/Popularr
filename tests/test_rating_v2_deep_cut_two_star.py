"""The V2 deep-cut rule takes the bottom non-singles from 3★ to 2★."""

from __future__ import annotations

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import (
    RatingV2Result,
    apply_deep_cut_two_star,
)


def _cfg(enabled: bool = True, threshold: float = 0.15) -> dict:
    return {
        "deep_cut_two_star": {
            "enabled": enabled,
            "album_percentile_max": threshold,
        }
    }


def test_a_low_album_non_single_becomes_two_stars():
    result = RatingV2Result(
        track_id="t1",
        stars=3,
        album_percentile=0.10,
        single_confidence="low",
    )

    assert apply_deep_cut_two_star(result, _cfg()) is True

    assert result.stars == 2
    assert "DEEP_CUT_2" in result.tokens
    assert result.demotion_reason == "DEEP_CUT_2"


def test_a_high_or_medium_single_is_untouched():
    for confidence in ("high", "medium"):
        result = RatingV2Result(
            track_id="t1",
            stars=3,
            album_percentile=0.10,
            single_confidence=confidence,
        )

        assert apply_deep_cut_two_star(result, _cfg()) is False
        assert result.stars == 3


def test_a_track_outside_the_bottom_decile_is_untouched():
    result = RatingV2Result(
        track_id="t1",
        stars=3,
        album_percentile=0.30,
        single_confidence="low",
    )

    assert apply_deep_cut_two_star(result, _cfg()) is False
    assert result.stars == 3


def test_four_and_five_star_tracks_are_untouched():
    result = RatingV2Result(
        track_id="t1",
        stars=4,
        album_percentile=0.05,
        single_confidence="low",
    )

    assert apply_deep_cut_two_star(result, _cfg()) is False
    assert result.stars == 4


def test_va_and_preserved_rows_are_untouched():
    va = RatingV2Result(
        track_id="t1",
        stars=3,
        album_percentile=0.05,
        single_confidence="low",
        va_mode=True,
    )
    preserved = RatingV2Result(
        track_id="t2",
        stars=3,
        album_percentile=0.05,
        single_confidence="low",
        preserved=True,
    )

    assert apply_deep_cut_two_star(va, _cfg()) is False
    assert apply_deep_cut_two_star(preserved, _cfg()) is False


def test_the_rule_can_be_disabled():
    result = RatingV2Result(
        track_id="t1",
        stars=3,
        album_percentile=0.05,
        single_confidence="low",
    )

    assert apply_deep_cut_two_star(result, _cfg(enabled=False)) is False
    assert result.stars == 3


def test_the_default_config_enables_the_rule():
    cfg = get_rating_v2_config({})

    assert cfg["deep_cut_two_star"]["enabled"] is True
    assert cfg["deep_cut_two_star"]["album_percentile_max"] == 0.15
