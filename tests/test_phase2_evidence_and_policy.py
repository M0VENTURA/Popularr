"""Phase 2: LB reliability, shrinkage, single classes, confidence, hysteresis."""

from __future__ import annotations

from types import SimpleNamespace

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.evidence import (
    LB_FULL,
    LB_LOW,
    LB_PARTIAL,
    catalogue_only_5star_allowed,
    campaign_confidence,
    deep_cut_displaces,
    hysteresis_stars,
    lb_reliability,
    rating_confidence,
    shrunk_catalogue_percentile,
    single_class,
    single_identity_confidence,
    single_timing_class,
)
from services.popularity.rating_v2.types import SingleClass, SingleTimingClass


def _cfg():
    return get_rating_v2_config({"rating_v2": {}})


class TestLBReliability:
    def test_full_partial_low(self):
        cfg = _cfg()
        assert lb_reliability(100, 20, cfg) == LB_FULL
        assert lb_reliability(25, 5, cfg) == LB_PARTIAL
        assert lb_reliability(24, 100, cfg) == LB_LOW
        assert lb_reliability(0, 0, cfg) == LB_LOW


class TestShrinkage:
    def test_zero_size_pulls_to_median(self):
        assert shrunk_catalogue_percentile(1.0, 0, _cfg()) == 0.5

    def test_shrinkage_formula(self):
        cfg = _cfg()  # reliability_k = 12
        # reliability = 12 / 24 = 0.5 -> 0.5 * 1.0 + 0.5 * 0.5
        assert abs(shrunk_catalogue_percentile(1.0, 12, cfg) - 0.75) < 1e-9

    def test_catalogue_only_5star_minimum(self):
        cfg = _cfg()
        assert catalogue_only_5star_allowed(7, cfg) is False
        assert catalogue_only_5star_allowed(8, cfg) is True
        relaxed = get_rating_v2_config(
            {"rating_v2": {"coverage": {"minimum_catalogue_tracks": 1}}}
        )
        assert catalogue_only_5star_allowed(3, relaxed) is True


class TestSingleEvidence:
    def test_identity_confidence(self):
        assert single_identity_confidence("user") == 1.0
        assert single_identity_confidence("confirmed") == 1.0
        assert single_identity_confidence("high") == 0.75
        assert single_identity_confidence("medium") == 0.55
        assert single_identity_confidence("low") == 0.20

    def test_timing_windows(self):
        cfg = _cfg()
        assert single_timing_class("2020-01-01", "2020-06-01", cfg) == (
            SingleTimingClass.PRE_ALBUM_SINGLE
        )
        assert single_timing_class("2020-09-01", "2020-06-01", cfg) == (
            SingleTimingClass.ALBUM_CYCLE_SINGLE
        )
        assert single_timing_class("2022-01-01", "2020-06-01", cfg) == (
            SingleTimingClass.POST_ALBUM_SINGLE
        )
        assert single_timing_class("2025-01-01", "2020-06-01", cfg) == (
            SingleTimingClass.RETROSPECTIVE_SINGLE
        )
        assert single_timing_class(None, "2020-06-01", cfg) == (
            SingleTimingClass.UNKNOWN
        )

    def test_campaign_strengths(self):
        assert campaign_confidence(SingleTimingClass.PRE_ALBUM_SINGLE) == 1.0
        assert campaign_confidence(SingleTimingClass.POST_ALBUM_SINGLE) == 0.70
        assert campaign_confidence(SingleTimingClass.RETROSPECTIVE_SINGLE) == 0.35

    def test_user_does_not_become_confirmed_album_cycle(self):
        cls = single_class(
            1.0, 0.0, SingleTimingClass.UNKNOWN, _cfg(), legacy_confidence="user"
        )
        assert cls is SingleClass.USER

    def test_unknown_timing_preserves_legacy_high(self):
        cls = single_class(
            0.75, 0.0, SingleTimingClass.UNKNOWN, _cfg(), legacy_confidence="high"
        )
        assert cls is SingleClass.HIGH

    def test_confirmed_album_cycle_needs_promotion_timing(self):
        cls = single_class(
            0.9, 1.0, SingleTimingClass.ALBUM_CYCLE_SINGLE, _cfg(),
            legacy_confidence="confirmed",
        )
        assert cls is SingleClass.CONFIRMED_ALBUM_CYCLE


class TestConfidenceAndPolicy:
    def test_rating_confidence_weighted(self):
        high = rating_confidence(
            recording_identity=1.0,
            lb_reliability_class=LB_FULL,
            catalogue_coverage=1.0,
            album_coverage=1.0,
            single_evidence=1.0,
            cfg=_cfg(),
        )
        low = rating_confidence(
            recording_identity=0.0,
            lb_reliability_class=LB_LOW,
            catalogue_coverage=0.0,
            album_coverage=0.0,
            single_evidence=0.0,
            cfg=_cfg(),
        )
        assert abs(high - 1.0) < 1e-9
        assert low < 0.3

    def test_hysteresis_only_for_v2_to_v2(self):
        cfg = _cfg()
        assert hysteresis_stars(4, 5, 0.90, cfg, previous_engine_version=1) == 5
        assert hysteresis_stars(4, 5, 0.90, cfg, previous_engine_version=2) == 4
        assert hysteresis_stars(4, 5, 0.95, cfg, previous_engine_version=2) == 5
        assert hysteresis_stars(5, 4, 0.90, cfg, previous_engine_version=2) == 5
        assert hysteresis_stars(5, 4, 0.80, cfg, previous_engine_version=2) == 4

    def test_deep_cut_displacement(self):
        cfg = _cfg()
        non_single = SimpleNamespace(catalogue_percentile=0.80, album_percentile=0.80)
        weak_single = SimpleNamespace(catalogue_percentile=0.60, album_percentile=0.60)
        assert deep_cut_displaces(non_single, weak_single, cfg) is True
        close = SimpleNamespace(catalogue_percentile=0.70, album_percentile=0.70)
        assert deep_cut_displaces(close, weak_single, cfg) is False
