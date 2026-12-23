"""Cover detection misses on imported/tracked albums.

Reported: "The cover detection doesn't seem to be detecting very well" after
the Halocene scan found only 1 cover on Masterpiece and 0 on Halocene Holidays.

Three gaps fixed:
1. A recording with no MusicBrainz work relation was treated as a conclusive
   negative, settling the track before the writer/title steps ran.
2. Unresolved rows were skipped unless the album was Various Artists or its
   release had been resolved, even when the metadata pass had not confirmed a
   search miss.
3. The metadata scan skipped MB lookup whenever the row already had a recording
   MBID + genres, so a missing work MBID was never filled even while the album
   completeness gate kept forcing rescans for it.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest


class _FakeMB:
    def __init__(self, recordings=None, search_results=None, work_recordings=None):
        self.recordings = recordings or {}
        self.search_results = search_results or []
        self.work_recordings = work_recordings or []
        self.calls: list[tuple] = []

    def get_recording(self, mbid, inc=""):
        self.calls.append(("get_recording", mbid, inc))
        return dict(self.recordings.get(mbid) or {})

    def search_recordings(self, query, limit=10):
        self.calls.append(("search_recordings", query))
        return list(self.search_results)

    def browse_work_recordings(self, work_mbid, inc="", limit=100):
        self.calls.append(("browse_work_recordings", work_mbid, inc))
        return list(self.work_recordings)

    def get_work(self, work_id, inc=""):
        self.calls.append(("get_work", work_id, inc))
        return {}

    def get_release(self, release_mbid, inc=None, timeout=None):
        self.calls.append(("get_release", release_mbid, inc))
        return {}

    def lookup_by_isrc(self, isrc, inc=""):
        self.calls.append(("lookup_by_isrc", isrc))
        return []


def _detector(fake, monkeypatch):
    import services.enrichment.cover_detector_impl as impl
    from services.enrichment.cover_detector_impl import CoverDetector

    det = CoverDetector(db_connection=None)
    det.mb = fake
    det._load_cover_checked_map = lambda ids: {}
    det._persist_checked = lambda *a, **k: None
    det._clear_unconfirmed_verdicts = lambda *a, **k: None
    monkeypatch.setattr(impl, "writer_coverage_for_artist", lambda *a, **k: 1.0)
    monkeypatch.setattr(impl, "is_common_writer_for_artist", lambda *a, **k: False)
    monkeypatch.setattr(impl, "track_has_original_by_artist", lambda *a, **k: False)
    monkeypatch.setattr(
        impl, "apply_cover_metadata_batch", lambda conn, updates: [
            u["track_id"] for u in updates
        ]
    )
    return det


class TestNoWorkRelationDoesNotSettleBeforeWriterStep:
    def test_writer_detection_still_runs(self, monkeypatch):
        # Halocene's MB recording has no work relation; the writer metadata
        # (Dolly Parton) is still enough to identify the cover.
        fake = _FakeMB(
            recordings={
                "rec-jolene": {
                    "id": "rec-jolene",
                    "title": "Jolene (Rock version)",
                    "artist-credit": [{"artist": {"name": "Halocene"}}],
                    "first-release-date": "2026-11-27",
                }
            }
        )
        det = _detector(fake, monkeypatch)
        det._is_writer_same_as_artist = lambda writer, artist: False
        original_calls: list[tuple] = []

        def _find_original(title, writer, **kwargs):
            original_calls.append((title, writer))
            return {
                "artist": "Dolly Parton",
                "year": 1973,
                "confidence": "medium",
            }

        det._find_original_recording = _find_original

        results = det.detect_covers_for_album(
            "Masterpiece",
            "Halocene",
            [{
                "id": "t1",
                "title": "Jolene (Rock version)",
                "artist": "Halocene",
                "recording_mbid": "rec-jolene",
                "writer": "Dolly Parton",
            }],
        )

        assert original_calls == [("Jolene (Rock version)", "Dolly Parton")]
        assert results
        assert results[0]["original_artist"] == "Dolly Parton"


class TestWorkCandidateFanOutIsBounded:
    def test_large_work_inspects_at_most_the_hard_cap_and_uses_light_fetches(self):
        from services.enrichment.cover_detector_impl import CoverDetector

        class _ManyRecordingsMB:
            def __init__(self):
                self.exact_calls = 0
                self.heavy_calls = 0

            def browse_work_recordings(self, work_id, inc="", limit=100, offset=0):
                if offset:
                    return []
                return [
                    {
                        "id": f"rec-{i:03d}",
                        "title": "Song",
                        "artist-credit": [{"artist": {"name": f"Artist {i}"}}],
                        "first-release-date": (
                            "2000-01-01" if i == 17 else f"2010-{1 + i % 9:02d}-01"
                        ),
                    }
                    for i in range(100)
                ]

            def get_work(self, work_id, inc=None):
                return {"id": work_id, "title": "Song", "relations": []}

            def get_recording(self, mbid, inc=""):
                self.heavy_calls += 1
                return {}

            def get_recording_exact(self, mbid, inc=""):
                self.exact_calls += 1
                artist = "The Original" if mbid == "rec-017" else mbid
                return {
                    "id": mbid,
                    "title": "Song",
                    "artist-credit": [{"artist": {"name": artist}}],
                    "first-release-date": "2000-01-01",
                    "work-relation-list": [
                        {"type": "performance", "work": {"id": "work-1"}}
                    ],
                }

            def get_artist(self, artist_id, inc=None):
                return {"id": artist_id, "relations": []}

        mb = _ManyRecordingsMB()
        det = CoverDetector(db_connection=None)
        det.mb = mb

        result = det._resolve_original_for_work(
            "work-1", performer="Covers Band", exclude_mbid="rec-self"
        )

        assert result is not None
        assert result["artist"] == "The Original"
        assert 0 < mb.exact_calls <= det._WORK_MAX_INSPECTIONS, (
            f"expected at most {det._WORK_MAX_INSPECTIONS} candidate details, "
            f"got {mb.exact_calls}"
        )
        assert mb.heavy_calls == 0, "candidate checks must use narrow recording includes"


class TestFailedStoredRecordingIdIsReResolved:
    def test_album_pass_searches_by_title_when_stored_id_fetch_fails(
        self, monkeypatch
    ):
        from services.enrichment.cover_detector_impl import CoverDetector

        fake = _FakeMB(
            recordings={},
            search_results=[{
                "id": "rec-good",
                "title": "Jolene (Rock version)",
                "artist-credit": [{"artist": {"name": "Halocene"}}],
            }],
        )
        det = CoverDetector(db_connection=None)
        det.mb = fake

        got = det._resolve_recording_mbid(
            {
                "id": "t1",
                "title": "Jolene (Rock version)",
                "artist": "Halocene",
                "recording_mbid": "rec-merged",
            },
            "Halocene",
            "Masterpiece",
            search_failed_stored=True,
        )
        assert got == "rec-good"

    def test_default_keeps_a_stored_id_when_the_fetch_fails(self):
        from services.enrichment.cover_detector_impl import CoverDetector

        fake = _FakeMB(recordings={})
        det = CoverDetector(db_connection=None)
        det.mb = fake

        got = det._resolve_recording_mbid(
            {
                "title": "Jolene (Rock version)",
                "artist": "Halocene",
                "recording_mbid": "rec-stored",
            },
            "Halocene",
        )
        assert got == "rec-stored"
        assert fake.calls == [("get_recording", "rec-stored", "artist-credits")]


class TestMetadataScanFillsMissingWorkMbid:
    @staticmethod
    def _resolve(monkeypatch, track):
        from services.popularity.stages import track_stage

        calls = []

        class _MB:
            def lookup_recording_metadata(self, *a, **k):
                calls.append((a, k))
                return {
                    "recording_mbid": "rec-1",
                    "work_mbid": "work-1",
                    "title": "Jolene (Rock version)",
                    "artist": "Halocene",
                    "artist_mbid": "artist-1",
                    "writer": "Dolly Parton",
                    "confidence": 0.9,
                }

            def get_composers_for_recording(self, *a, **k):
                return []

        monkeypatch.setattr(track_stage, "get_shared_mb_service", lambda: _MB())
        result = track_stage._resolve_track_mb_metadata(
            track_id="t1",
            track=track,
            track_title="Jolene (Rock version)",
            track_artist="Halocene",
            frozen_track=False,
            force_meta=False,
            options={},
        )
        return result, calls

    def test_a_missing_work_mbid_triggers_the_lookup_even_with_recording_and_genres(
        self, monkeypatch
    ):
        track = {
            "id": "t1",
            "title": "Jolene (Rock version)",
            "artist": "Halocene",
            "recording_mbid": "rec-1",
            "mbid": "rec-1",
            "musicbrainz_genres": ["Rock"],
            "musicbrainz_workid": "",
        }
        result, calls = self._resolve(monkeypatch, track)

        assert calls, "the missing work MBID must not be skipped by track_stage"
        assert result["payload"].get("musicbrainz_workid") == "work-1"
        assert result["payload"].get("work_mbid") == "work-1"

    def test_a_batch_recording_without_a_work_still_fetches_recording_details(
        self, monkeypatch
    ):
        track = {
            "id": "t1",
            "title": "Jolene (Rock version)",
            "artist": "Halocene",
            "recording_mbid": "rec-1",
            "musicbrainz_genres": ["Rock"],
            "musicbrainz_workid": "",
        }
        from services.popularity.stages import track_stage

        calls = []

        class _MB:
            def lookup_recording_metadata(self, *a, **k):
                calls.append((a, k))
                return {
                    "recording_mbid": "rec-1",
                    "work_mbid": "work-batch",
                    "title": "Jolene (Rock version)",
                    "artist": "Halocene",
                    "artist_mbid": "artist-1",
                    "writer": "Dolly Parton",
                    "confidence": 0.9,
                }

            def get_composers_for_recording(self, *a, **k):
                return []

        monkeypatch.setattr(track_stage, "get_shared_mb_service", lambda: _MB())
        batch_key = track_stage.album_recording_batch_key(
            "Halocene", "Jolene (Rock version)", track
        )
        result = track_stage._resolve_track_mb_metadata(
            track_id="t1",
            track=track,
            track_title="Jolene (Rock version)",
            track_artist="Halocene",
            frozen_track=False,
            force_meta=False,
            options={
                "mb_batch_metadata": {
                    batch_key: {
                        "recording_mbid": "rec-1",
                        "title": "Jolene (Rock version)",
                    }
                }
            },
        )
        assert calls, "a batch recording without a work MBID must fetch details"
        assert result["payload"].get("musicbrainz_workid") == "work-batch"

    def test_a_stored_or_recently_checked_work_mbid_keeps_the_fast_skip(
        self, monkeypatch
    ):
        stored = {
            "id": "t1",
            "title": "Jolene (Rock version)",
            "artist": "Halocene",
            "recording_mbid": "rec-1",
            "musicbrainz_genres": ["Rock"],
            "musicbrainz_workid": "work-stored",
        }
        result, calls = self._resolve(monkeypatch, stored)
        assert calls == []
        assert result["payload"] == {}

        recently_checked = {
            "id": "t2",
            "title": "Jolene (Rock version)",
            "artist": "Halocene",
            "recording_mbid": "rec-1",
            "musicbrainz_genres": ["Rock"],
            "musicbrainz_workid": "",
            "work_mbid_checked_at": datetime.now(timezone.utc).isoformat(),
        }
        _result, calls2 = self._resolve(monkeypatch, recently_checked)
        assert calls2 == []

    def test_a_successful_lookup_stamps_work_absence_despite_an_open_breaker(
        self, monkeypatch
    ):
        """A concurrent 503 must not erase a completed row's check stamp.

        Without the stamp, a recording that genuinely has no MusicBrainz work
        relation stays "missing work MBID" and forces the whole album to rerun
        on every scan.
        """
        from services.popularity.stages import track_stage

        monkeypatch.setattr(track_stage, "_mb_circuit_drops", lambda: 1)
        monkeypatch.setattr(track_stage, "_mb_remaining_seconds", lambda: 8.0)

        class _MB:
            def lookup_recording_metadata(self, *a, **k):
                return {
                    "recording_mbid": "rec-1",
                    "title": "In Cold Blood",
                    "artist": "Violet Orlandi",
                    "confidence": 1.0,
                }

            def get_composers_for_recording(self, *a, **k):
                return []

        monkeypatch.setattr(track_stage, "get_shared_mb_service", lambda: _MB())
        result = track_stage._resolve_track_mb_metadata(
            track_id="t1",
            track={
                "id": "t1",
                "title": "In Cold Blood",
                "artist": "Violet Orlandi",
                "recording_mbid": "rec-1",
                "musicbrainz_genres": ["Rock"],
                "musicbrainz_workid": "",
            },
            track_title="In Cold Blood",
            track_artist="Violet Orlandi",
            frozen_track=False,
            force_meta=False,
            options={},
        )

        assert "musicbrainz_workid" not in result["payload"]
        assert "work_mbid_checked_at" in result["payload"]
