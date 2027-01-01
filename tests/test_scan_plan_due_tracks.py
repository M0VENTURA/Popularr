"""The per-album scan plan: which tracks a non-forced pass can actually change.

Reported (Ad Infinitum — Abyss): the scan checked ONE track and logged 10 as
"Preserved · popularity frozen" — yet the whole album went through enrichment,
a MusicBrainz breaker wait and the tag-write queue. ``album_due_track_ids``
names only the tracks with a gap or stale data, so the runner can restrict the
pass to them and carry the rest as stored context.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from services.popularity import scan_stage_runner as runner


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fresh_track(track_id: str, **overrides):
    track = {
        "id": track_id,
        "title": f"Track {track_id}",
        "year": "2020",
        "genres": "Rock",
        "final_score": 0.5,
        "musicbrainz_albumtype": "album",
        "recording_mbid": "mbid-" + track_id,
        "listenbrainz_listens": 100,
        "listenbrainz_last_updated": _now(),
        "lastfm_listeners": 200,
        "lastfm_last_updated": _now(),
        "single_detection_last_updated": _now(),
    }
    track.update(overrides)
    return track


class TestATrackIsDueWhenThePassCanChangeIt:
    def test_a_fresh_scored_track_is_not_due(self):
        due = runner.album_due_track_ids(
            [_fresh_track("a")], options={}
        )
        assert due == []

    def test_a_track_without_a_score_is_due(self):
        due = runner.album_due_track_ids(
            [_fresh_track("a"), _fresh_track("b", final_score=None)], options={}
        )
        assert due == ["b"]

    def test_a_track_missing_metadata_is_due(self):
        due = runner.album_due_track_ids(
            [_fresh_track("a"), _fresh_track("b", musicbrainz_albumtype="")], options={}
        )
        assert "b" in due
        assert "a" not in due

    def test_a_track_with_stale_popularity_stamps_is_due(self):
        old = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()
        # A recent release: mature tracks are frozen and never re-fetched.
        stale = _fresh_track(
            "b",
            year="2026",
            listenbrainz_last_updated=old,
            lastfm_last_updated=old,
            listenbrainz_listens=0,
            lastfm_listeners=0,
        )
        due = runner.album_due_track_ids([_fresh_track("a"), stale], options={})
        assert due == ["b"]

    def test_a_track_without_a_singles_verdict_is_due_in_a_full_pass(self):
        due = runner.album_due_track_ids(
            [_fresh_track("a"), _fresh_track("b", single_detection_last_updated=None)],
            options={},
        )
        assert "b" in due


class TestTheModesSelectWhatTheyCheck:
    def test_metadata_only_ignores_a_singles_gap(self):
        due = runner.album_due_track_ids(
            [_fresh_track("a", single_detection_last_updated=None)],
            options={"metadata_only": True},
        )
        assert due == []

    def test_finalise_only_keeps_every_track(self):
        tracks = [_fresh_track("a"), _fresh_track("b")]
        assert runner.album_due_track_ids(tracks, options={"finalise_only": True}) == [
            "a", "b",
        ]


class TestTheRunnerWiresThePlan:
    """The album loop uses the plan: jobs filtered, context rows added, wait skipped."""

    @staticmethod
    def _source() -> str:
        import inspect

        return inspect.getsource(runner.run_scan)

    def test_the_track_jobs_are_filtered_by_the_due_ids(self):
        src = self._source()
        assert "elif _due_track_ids is not None:" in src
        assert "if _ctx_track_id not in _due_track_ids:" in src

    def test_fresh_siblings_are_carried_as_stored_context(self):
        src = self._source()
        assert "_partial_album = _track_scoped or _due_track_ids is not None" in src

    def test_the_breaker_wait_is_skipped_when_no_due_track_needs_metadata(self):
        src = self._source()
        assert "_due_track_ids is None or _due_needs_metadata" in src

    def test_a_pending_album_level_heal_disables_the_subset(self):
        src = self._source()
        assert "_album_level_force" in src
        assert "and not _album_level_force" in src
