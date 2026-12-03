"""Album-size ceilings: scarce 5★ slots and single exceptions."""

from __future__ import annotations

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import (
    five_star_slots,
    single_exception_limit,
    upper_tier_max,
)


def _cfg():
    return get_rating_v2_config({"rating_v2": {}})


class TestFiveStarSlots:
    def test_an_ep_gets_one_ordinary_five(self):
        assert five_star_slots(4, "solid", _cfg()) == 1
        assert five_star_slots(4, "peak", _cfg()) == 2

    def test_a_ten_track_album_gets_three_or_four(self):
        assert five_star_slots(10, "solid", _cfg()) == 3
        assert five_star_slots(10, "peak", _cfg()) == 4

    def test_a_large_album_keeps_three_or_four(self):
        assert five_star_slots(25, "solid", _cfg()) == 3
        assert five_star_slots(25, "peak", _cfg()) == 4


class TestUpperTierCeilings:
    def test_the_combined_ceiling_matches_the_table(self):
        cfg = _cfg()
        assert upper_tier_max(4, cfg) == 2
        assert upper_tier_max(8, cfg) == 3
        assert upper_tier_max(10, cfg) == 5
        assert upper_tier_max(14, cfg) == 6
        assert upper_tier_max(18, cfg) == 8
        assert upper_tier_max(25, cfg) == 10

    def test_single_exceptions_are_per_album_size(self):
        cfg = _cfg()
        assert single_exception_limit(4, cfg) == 0
        assert single_exception_limit(8, cfg) == 1
        assert single_exception_limit(10, cfg) == 1
        assert single_exception_limit(18, cfg) == 2
        assert single_exception_limit(25, cfg) == 2
