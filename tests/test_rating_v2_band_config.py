"""Per-band 5★/exception editing and list-field parsing."""

from __future__ import annotations

from services.popularity.rating_v2.config import _parse_bands, get_rating_v2_config


def test_per_band_syntax_sets_normal_peak_and_exceptions():
    bands = _parse_bands(
        "3-5:normal=1,peak=2,exceptions=0;6-8:normal=2,peak=3,exceptions=1"
    )
    by_span = {(b["min_tracks"], b["max_tracks"]): b for b in bands}
    assert by_span[(3, 5)]["max_5_normal"] == 1
    assert by_span[(3, 5)]["max_5_peak"] == 2
    assert by_span[(3, 5)]["single_exceptions"] == 0
    assert by_span[(6, 8)]["max_5_normal"] == 2
    assert by_span[(6, 8)]["single_exceptions"] == 1


def test_the_compact_form_still_works():
    bands = _parse_bands("3-5:2,6-8:3")
    by_span = {(b["min_tracks"], b["max_tracks"]): b for b in bands}
    assert by_span[(3, 5)]["max_4plus"] == 2
    assert by_span[(6, 8)]["max_4plus"] == 3


def test_band_defaults_include_the_one_and_two_track_bands():
    caps = get_rating_v2_config({})["upper_tier_limits"]
    spans = {(b["min_tracks"], b["max_tracks"]) for b in caps["track_bands"]}
    assert (1, 1) in spans and (2, 2) in spans


def test_the_default_bands_carry_their_own_5star_limits():
    caps = get_rating_v2_config({})["upper_tier_limits"]
    by_span = {(b["min_tracks"], b["max_tracks"]): b for b in caps["track_bands"]}
    assert by_span[(17, 20)]["max_5_normal"] == 3
    assert by_span[(17, 20)]["max_5_peak"] == 4
    assert by_span[(17, 20)]["single_exceptions"] == 2
