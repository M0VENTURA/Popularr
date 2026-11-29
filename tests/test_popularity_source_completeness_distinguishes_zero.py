"""A source that was ASKED and returned zero must not be re-asked forever.

⭐⭐ THE DEFECT.

``popularity_sources_are_complete`` required BOTH sources non-zero:

    return (
        int(track.get("lastfm_listeners") or 0) > 0
        and int(track.get("listenbrainz_listens") or 0) > 0
    )

A track with no ListenBrainz presence can never satisfy that, so it stayed
"incomplete" forever. The cached-score path was always declined, and Last.fm was
re-queried for it on EVERY scan — for a fact that cannot change. Each re-query is
3–6 API calls.

From the 66,127-track export: 20,624 tracks carry no Last.fm count, and a large
share have none from ListenBrainz either. That repeat spend is the single
largest avoidable Last.fm cost, and it matters now the API is being metered.

THE RULE.

"Never asked" and "asked, got zero" are different questions. Both stages stamp
``*_last_updated`` when a provider was consulted and answered — including a
genuine zero. So:

    missing count + timestamp      -> ASKED, may be reused
    missing count + no timestamp   -> never asked, must still fetch
"""

from __future__ import annotations

from services.popularity.popularity_cache_policy import (
    popularity_sources_are_complete,
)

STAMP = "2026-01-01T00:00:00+00:00"


def _track(**overrides):
    base = {
        "lastfm_listeners": 0,
        "listenbrainz_listens": 0,
        "lastfm_last_updated": None,
        "listenbrainz_last_updated": None,
    }
    base.update(overrides)
    return base


class TestAZeroThatWasAskedIsComplete:
    def test_a_track_with_no_listenbrainz_presence_is_complete(self) -> None:
        """THE REPORTED LEAK: this used to re-query Last.fm on every scan."""
        track = _track(
            lastfm_listeners=500,
            listenbrainz_listens=0,
            lastfm_last_updated=STAMP,
            listenbrainz_last_updated=STAMP,
        )
        assert popularity_sources_are_complete(track) is True

    def test_both_sources_zero_but_both_asked_is_complete(self) -> None:
        track = _track(
            lastfm_last_updated=STAMP,
            listenbrainz_last_updated=STAMP,
        )
        assert popularity_sources_are_complete(track) is True


class TestANeverAskedSourceStillForcesAFetch:
    def test_a_missing_listenbrainz_stamp_is_incomplete(self) -> None:
        track = _track(lastfm_listeners=500, lastfm_last_updated=STAMP)
        assert popularity_sources_are_complete(track) is False, (
            "no ListenBrainz timestamp means it was never asked"
        )

    def test_a_missing_lastfm_stamp_is_incomplete(self) -> None:
        track = _track(
            listenbrainz_listens=40, listenbrainz_last_updated=STAMP
        )
        assert popularity_sources_are_complete(track) is False

    def test_nothing_asked_at_all_is_incomplete(self) -> None:
        """CONTROL: a brand-new row must be fetched."""
        assert popularity_sources_are_complete(_track()) is False


class TestTheStickyZeroProtectionSurvives:
    """The rule this replaced existed to stop a zero freezing forever."""

    def test_a_stale_zero_without_a_stamp_is_refetched(self) -> None:
        """CONTROL: the old bug must not come back."""
        track = _track(
            lastfm_listeners=0,
            listenbrainz_listens=800,
            listenbrainz_last_updated=STAMP,
        )
        assert popularity_sources_are_complete(track) is False, (
            "a zero Last.fm count with no timestamp is 'not yet fetched', not "
            "'no audience' — it must be re-queried"
        )

    def test_evidence_on_one_source_does_not_mask_the_other(self) -> None:
        track = _track(
            lastfm_listeners=900,
            lastfm_last_updated=STAMP,
            listenbrainz_listens=0,
        )
        assert popularity_sources_are_complete(track) is False


class TestTheCoercionsMatchTheScoringPath:
    def test_string_counts_are_judged_like_integers(self) -> None:
        track = _track(
            lastfm_listeners="500",
            listenbrainz_listens="0",
            lastfm_last_updated=STAMP,
            listenbrainz_last_updated=STAMP,
        )
        assert popularity_sources_are_complete(track) is True

    def test_a_bad_value_is_incomplete_rather_than_raising(self) -> None:
        assert popularity_sources_are_complete(
            {"lastfm_listeners": "not-a-number"}
        ) is False

    def test_datetime_objects_are_accepted(self) -> None:
        from datetime import datetime, timezone

        stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
        track = _track(
            lastfm_listeners=10,
            lastfm_last_updated=stamp,
            listenbrainz_last_updated=stamp,
        )
        assert popularity_sources_are_complete(track) is True
