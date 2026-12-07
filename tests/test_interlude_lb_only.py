"""The interlude LB outlier filter is ListenBrainz-only."""

from __future__ import annotations

from services.popularity.popularity_math import is_interlude_lb_outlier

ALBUM = [120, 150, 180, 200, 240, 260]


def test_an_inflated_lb_count_on_a_short_track_is_flagged():
    assert is_interlude_lb_outlier(
        duration_seconds=50,
        lastfm_listeners=0,
        listenbrainz_listens=20_600,
        album_lb_listens=ALBUM,
        min_lb=500,
    ) is True


def test_it_works_without_any_lastfm_data_at_all():
    """V2 has no Last.fm term, so a zero Last.fm count must not disable it."""
    assert is_interlude_lb_outlier(
        duration_seconds=50,
        lastfm_listeners=0,
        listenbrainz_listens=20_600,
        album_lb_listens=ALBUM,
    ) is True


def test_a_normal_short_track_is_not_flagged():
    assert is_interlude_lb_outlier(
        duration_seconds=50,
        lastfm_listeners=1000,
        listenbrainz_listens=200,
        album_lb_listens=ALBUM,
    ) is False


def test_a_long_track_is_never_an_interlude_outlier():
    assert is_interlude_lb_outlier(
        duration_seconds=400,
        lastfm_listeners=0,
        listenbrainz_listens=99_999,
        album_lb_listens=ALBUM,
    ) is False


def test_the_legacy_lf_lb_form_still_works():
    pairs = [(1000, 100)] * 6
    assert is_interlude_lb_outlier(
        duration_seconds=50,
        lastfm_listeners=1000,
        listenbrainz_listens=20_600,
        album_lf_lb_pairs=pairs,
    ) is True
