"""A static back catalogue is not re-queried every week.

⭐⭐ WHY THIS CHANGED.

``get_cache_duration_hours`` returned 168 hours (7 days) for anything 3+ years
old. The Last.fm API is moving to a paid model, and re-asking a 1998 album's
listener count weekly spends the metered budget re-learning a number that moved
by a rounding error.

The mature window is now 30 days. Measured against the reviewed collection, the
overwhelming majority of the library is 3+ years old, so this is where the
repeat cost actually was.

⚠️ ONLY SAFE BECAUSE COMPLETENESS IS A SEPARATE CHECK.

A longer TTL would be dangerous if it could freeze a source that was NEVER
ASKED — the track would keep a stale score for a month. That is guarded by
``popularity_sources_are_complete``, which is consulted independently of age:
a score missing a source with no ``*_last_updated`` stamp is refused however
fresh the cache looks. The tests below pin both halves.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.popularity import popularity_cache_policy as policy


class TestTheWindowByAge:
    def test_a_mature_track_is_cached_for_a_month(self) -> None:
        year = datetime.now().year - 25
        assert policy.get_cache_duration_hours(year) == 720

    def test_a_middle_aged_track_is_cached_for_a_week(self) -> None:
        year = datetime.now().year - 2
        assert policy.get_cache_duration_hours(year) == 168

    def test_a_current_release_is_cached_for_a_day(self) -> None:
        year = datetime.now().year
        assert policy.get_cache_duration_hours(year) == 24

    def test_an_unknown_year_gets_the_conservative_answer(self) -> None:
        """CONTROL: no evidence means no relaxation."""
        for missing in (None, 0, "", "not-a-year"):
            assert policy.get_cache_duration_hours(missing) == 24

    def test_a_year_string_is_parsed(self) -> None:
        """The column is TEXT and can be "1998" or "1998-06-01"."""
        year = str(datetime.now().year - 10)
        assert policy.get_cache_duration_hours(year) == 720

    def test_the_windows_are_ordered_by_age(self) -> None:
        """A younger release must never be cached LONGER than an older one."""
        now = datetime.now().year
        mature = policy.get_cache_duration_hours(now - 10)
        middle = policy.get_cache_duration_hours(now - 2)
        young = policy.get_cache_duration_hours(now)
        assert mature > middle > young

    def test_the_mature_window_is_days_not_months(self) -> None:
        """30 days is defensible for a static catalogue; a year is not.

        Popularity does still drift, and the score feeds playlist ordering — a
        window so long the numbers never refresh would make the playlists stale
        by design.
        """
        assert 24 * 7 <= policy._MATURE_CACHE_HOURS <= 24 * 60


class TestCompletenessIsStillIndependent:
    """The guard that makes a long TTL safe."""

    def test_a_never_asked_source_is_incomplete_at_any_age(self) -> None:
        """⭐ THE FAILURE MODE A NAIVE TTL BUMP WOULD INTRODUCE.

        A zero with no timestamp means "never asked". If the long cache window
        were the only check, that track would keep a stale zero for a month.
        """
        track = {
            "lastfm_listeners": 500,
            "lastfm_last_updated": datetime.now(timezone.utc).isoformat(),
            "listenbrainz_listens": 0,
            "listenbrainz_last_updated": None,   # never asked
        }
        assert policy.popularity_sources_are_complete(track) is False

    def test_an_asked_zero_is_complete(self) -> None:
        """CONTROL: "asked, got zero" is a fact and must not be re-fetched.

        Re-querying it every scan was the largest avoidable Last.fm cost
        measured on the export.
        """
        stamp = datetime.now(timezone.utc).isoformat()
        track = {
            "lastfm_listeners": 500,
            "lastfm_last_updated": stamp,
            "listenbrainz_listens": 0,
            "listenbrainz_last_updated": stamp,
        }
        assert policy.popularity_sources_are_complete(track) is True

    def test_both_sources_present_is_complete(self) -> None:
        track = {"lastfm_listeners": 10, "listenbrainz_listens": 20}
        assert policy.popularity_sources_are_complete(track) is True


class TestTheCacheIsActuallyUsed:
    def test_a_verdict_inside_the_window_is_reused(self) -> None:
        stamp = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
        track = {
            "year": str(datetime.now().year - 10),
            "lastfm_last_updated": stamp,
            "lastfm_listeners": 100,
        }
        assert policy.should_use_cached_score(track) is True

    def test_a_verdict_older_than_the_window_is_not(self) -> None:
        stamp = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
        track = {
            "year": str(datetime.now().year - 10),
            "lastfm_last_updated": stamp,
            "lastfm_listeners": 100,
        }
        assert policy.should_use_cached_score(track) is False
