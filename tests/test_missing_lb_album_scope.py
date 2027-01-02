"""The "missing ListenBrainz data only" scan scopes ALBUMS and TRACKS, not just artists.

REPORTED (unified scan log)::

    Missing ListenBrainz data only — 309 artist(s) queued
    Artist 1/309: Abney Park
    Starting Normal Scan: Abney Park · 24 album(s) · 286 track(s)

One train missing ListenBrainz data queued the artist, and the scan then walked
all 24 of the artist's albums — every track "Preserved · popularity frozen",
every album waiting on the MusicBrainz breaker. The flag only selected the
ARTIST list; the pass itself was a full scan.

Now the flag rides the scan options: an album with no track missing LB data is
skipped, and an album that is in scope runs ONLY its tracks without a
ListenBrainz answer (the rest are stored context) — no metadata enrichment,
no cover pass, no tag sync.
"""

from __future__ import annotations

from datetime import datetime, timezone

from services.popularity import scan_stage_runner as runner


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _track(track_id: str, **overrides):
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


class TestTrackMissingListenBrainz:
    def test_no_stamp_and_no_listens_is_missing(self):
        assert runner._track_missing_listenbrainz(
            {"listenbrainz_last_updated": None, "listenbrainz_listens": None}
        ) is True

    def test_a_stamp_means_the_source_was_asked(self):
        assert runner._track_missing_listenbrainz(
            {"listenbrainz_last_updated": _now(), "listenbrainz_listens": 0}
        ) is False

    def test_listens_without_a_stamp_is_data_not_a_gap(self):
        """The ISRC sync copies listens without the stamp — not a gap."""
        assert runner._track_missing_listenbrainz(
            {"listenbrainz_last_updated": None, "listenbrainz_listens": 4321}
        ) is False

    def test_zero_listens_without_a_stamp_is_still_missing(self):
        assert runner._track_missing_listenbrainz(
            {"listenbrainz_last_updated": None, "listenbrainz_listens": 0}
        ) is True


class TestTheDuePlanOnlyKeepsMissingLbTracks:
    def test_only_the_missing_lb_track_is_due(self):
        tracks = [
            _track("done"),
            _track("missing", listenbrainz_last_updated=None, listenbrainz_listens=0),
            _track("done2"),
        ]
        due = runner.album_due_track_ids(
            tracks, options={"missing_lb_only": True}
        )
        assert due == ["missing"]

    def test_other_gaps_do_not_make_a_track_due_in_this_pass(self):
        """A track WITH LB data stays out even when it misses metadata."""
        tracks = [
            _track("has_lb"),
            _track(
                "missing",
                listenbrainz_last_updated=None,
                listenbrainz_listens=0,
                final_score=None,
                musicbrainz_albumtype="",
            ),
        ]
        due = runner.album_due_track_ids(tracks, options={"missing_lb_only": True})
        assert due == ["missing"]

    def test_every_track_may_be_due(self):
        tracks = [
            _track("a", listenbrainz_last_updated=None, listenbrainz_listens=None),
            _track("b", listenbrainz_last_updated=None, listenbrainz_listens=0),
        ]
        assert runner.album_due_track_ids(
            tracks, options={"missing_lb_only": True}
        ) == ["a", "b"]

    def test_without_the_flag_the_plan_is_unchanged(self):
        tracks = [_track("fresh")]
        assert runner.album_due_track_ids(tracks, options={}) == []


class TestThePipelineCarriesTheFlag:
    def _patch(self, monkeypatch, missing):
        import services.scanning.pipelines.popularity_pipeline as pp
        import db.repositories.library as library_mod

        monkeypatch.setattr(
            library_mod, "get_artists_missing_listenbrainz", lambda: list(missing)
        )
        monkeypatch.setattr(pp, "get_scan_progress_path", lambda _t: "progress.json")
        monkeypatch.setattr(pp, "write_progress_with_current_artist", lambda *a, **k: None)
        monkeypatch.setattr(pp, "is_stop_requested", lambda _p: False)
        monkeypatch.setattr(pp, "record_scan", lambda *a, **k: None)
        monkeypatch.setattr(pp, "log_unified", lambda *a, **k: None)
        return pp

    def test_the_full_scan_receives_missing_lb_only_in_its_scan_options(self, monkeypatch):
        pp = self._patch(monkeypatch, ["Alpha"])
        seen: dict = {}

        def _fake_full(**kwargs):
            seen.update(kwargs)

        monkeypatch.setattr(pp, "_run_full_scan_as_artist_pipeline", _fake_full)
        pp.run_popularity_mode(mode="all", missing_lb_only=True)

        assert seen.get("artists") == ["Alpha"]
        assert (seen.get("scan_options") or {}).get("missing_lb_only") is True

    def test_the_popularity_mode_receives_missing_lb_only(self, monkeypatch):
        pp = self._patch(monkeypatch, ["Alpha"])
        seen: dict = {}

        def _fake_scan(**kwargs):
            seen.update(kwargs)
            return True

        monkeypatch.setattr(pp, "run_popularity_scan", _fake_scan)
        pp.run_popularity_mode(mode="popularity", missing_lb_only=True)

        assert seen.get("missing_lb_only") is True
        assert seen.get("artists") == ["Alpha"]

    def test_without_the_flag_nothing_is_added(self, monkeypatch):
        pp = self._patch(monkeypatch, ["Alpha"])
        seen: dict = {}

        def _fake_scan(**kwargs):
            seen.update(kwargs)
            return True

        monkeypatch.setattr(pp, "run_popularity_scan", _fake_scan)
        pp.run_popularity_mode(mode="popularity")

        assert "missing_lb_only" not in seen


class TestTheRunnerScopesAlbumsAndTracks:
    @staticmethod
    def _source() -> str:
        import inspect

        return inspect.getsource(runner.run_scan)

    def test_an_album_with_nothing_missing_is_skipped(self):
        src = self._source()
        assert "options.get(\"missing_lb_only\")" in src
        assert "not any(_track_missing_listenbrainz(_t) for _t in tracks)" in src, (
            "the album gate must skip albums that have no missing-LB track"
        )

    def test_the_missing_lb_pass_takes_a_due_subset_without_metadata(self):
        src = self._source()
        assert "_missing_lb_only = bool(options.get(\"missing_lb_only\"))" in src
        assert "_due_needs_metadata = False" in src
        assert "album_due_track_ids(tracks, options=options)" in src

    def test_the_missing_lb_pass_skips_cover_detection(self):
        src = self._source()
        assert "elif _missing_lb_only:" in src
        assert "and not _missing_lb_only" in src, (
            "the metadata proposal and tag sync must be skipped for the pass"
        )

    def test_the_musicbrainz_breaker_wait_is_skipped(self):
        src = self._source()
        assert 'if not options.get("missing_lb_only"):' in src, (
            "a missing-ListenBrainz pass is a ListenBrainz lookup — an open "
            "MusicBrainz breaker must not park its albums"
        )
