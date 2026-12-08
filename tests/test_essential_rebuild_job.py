"""The "Rebuild all Essential Collections" job.

WHY A JOB
---------
``_refresh_all_essential_collections`` reconciles the FULL eligible set, and it
was reachable from only two places — neither a scan. A full scan built
collections only for the artists it REACHED, so coverage rotated between runs
while the total stayed flat (report 26).

⚠️ THE JOB MUST BE VISIBLE FROM EVERY WORKER. Hypercorn runs 4 processes with
independent module globals; an in-memory-only registry meant the status poll
usually landed on a worker that had never heard of the job. That is the exact
bug the popularity export had, and this mirrors its fix.

⚠️ AND IT MUST BE RUNNABLE WITHOUT DELETING ANYTHING. ``dry_run`` exists so the
report can be produced before anyone commits to writing.
"""

from __future__ import annotations

import json

import pytest

from services.popularity import essential_rebuild_service as svc


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """A private exports root per test, and an empty local registry."""
    monkeypatch.setattr(svc.job_store, "exports_root", lambda: str(tmp_path))
    monkeypatch.setattr(svc, "_JOBS", {})
    yield


class TestCrossWorkerVisibility:
    def test_a_job_written_by_one_worker_is_readable_by_another(self):
        """The registry is cleared to simulate a DIFFERENT process."""
        job = {
            "id": "abc123",
            "status": "done",
            "created": 1.0,
            "built": 17,
            "skipped": 3,
            "skipped_reasons": {"filters_dropped_below_minimum": 3},
        }
        svc._persist(job)

        # A fresh worker has no local record.
        svc._JOBS.clear()
        found = svc.get_job("abc123")
        assert found is not None
        assert found["built"] == 17
        assert found["skipped_reasons"] == {"filters_dropped_below_minimum": 3}

    def test_an_unknown_job_is_none_not_an_error(self):
        assert svc.get_job("does-not-exist") is None

    def test_the_record_is_written_before_the_thread_starts(self, monkeypatch):
        """A poll that beats the worker must still resolve."""
        monkeypatch.setattr(svc, "_worker", lambda *a, **k: None)
        seen: list[str] = []

        def fake_thread(*, target, args, kwargs, name, daemon):
            # The sidecar must already exist at this point.
            assert svc.job_store.load_job(args[0]["id"], prefix=svc._JOB_PREFIX)
            seen.append("checked")

            class _T:
                def start(self):
                    pass

            return _T()

        monkeypatch.setattr(svc.threading, "Thread", fake_thread)
        svc.create_rebuild_job()
        assert seen == ["checked"]

    def test_latest_returns_the_newest_record(self, monkeypatch):
        monkeypatch.setattr(svc, "_worker", lambda *a, **k: None)
        monkeypatch.setattr(
            svc.threading,
            "Thread",
            lambda **k: type("T", (), {"start": lambda self: None})(),
        )
        first = svc.create_rebuild_job()
        second = svc.create_rebuild_job()
        latest = svc.latest_job()
        assert latest is not None
        assert latest["id"] in (first["id"], second["id"])


class TestTheWritePath:
    def _fake_coverage(self, monkeypatch, rows):
        from services.popularity import essential_coverage_service as cov

        monkeypatch.setattr(
            cov,
            "build_coverage_report",
            lambda **k: {
                "artists": rows,
                "eligible": len(rows),
                "with_collection": 0,
                "missing": len(rows),
                "min_stars": 4,
                "min_tracks": 12,
                "by_reason": {},
            },
        )

    def test_below_minimum_and_excluded_artists_are_not_attempted(self, monkeypatch):
        from services.popularity import essential_coverage_service as cov

        self._fake_coverage(
            monkeypatch,
            [
                {"artist": "Small", "reason": cov.REASON_BELOW_MIN_TRACKS},
                {"artist": "VA", "reason": cov.REASON_EXCLUDED_ARTIST},
            ],
        )
        attempted: list[str] = []
        import services.popularity.stages.finalise_stage as fs

        monkeypatch.setattr(
            fs,
            "_sync_essential_playlist",
            lambda artist, **k: attempted.append(artist) or True,
        )

        job = dict(id="j1", status="pending", skipped_reasons={}, failures=[])
        svc._persist(job)
        svc._worker(job, only_missing=True, dry_run=True)
        assert attempted == [], "an ineligible artist must never be built"
        assert job["skipped"] == 2
        assert job["skipped_reasons"]["below_min_tracks"] == 1
        assert job["skipped_reasons"]["excluded_artist"] == 1

    def test_a_filtered_artist_is_counted_separately_from_a_build(
        self, monkeypatch
    ):
        from services.popularity import essential_coverage_service as cov

        self._fake_coverage(
            monkeypatch, [{"artist": "Quiet", "reason": cov.REASON_NOT_VISITED}]
        )
        import services.popularity.stages.finalise_stage as fs

        monkeypatch.setattr(fs, "_sync_essential_playlist", lambda artist, **k: False)

        job = dict(
            id="j2", status="pending", skipped_reasons={}, failures=[], built=0
        )
        svc._persist(job)
        svc._worker(job, only_missing=True, dry_run=True)
        assert job["built"] == 0
        assert job["skipped"] == 1
        assert job["skipped_reasons"]["filters_dropped_below_minimum"] == 1

    def test_a_raised_build_is_recorded_not_swallowed(self, monkeypatch):
        from services.popularity import essential_coverage_service as cov

        self._fake_coverage(
            monkeypatch, [{"artist": "Broken", "reason": cov.REASON_NOT_VISITED}]
        )
        import services.popularity.stages.finalise_stage as fs

        def boom(artist, **k):
            raise RuntimeError("navidrome down")

        monkeypatch.setattr(fs, "_sync_essential_playlist", boom)

        job = dict(id="j3", status="pending", skipped_reasons={}, failures=[])
        svc._persist(job)
        svc._worker(job, only_missing=True, dry_run=False)
        assert job["failed"] == 1
        assert job["failures"][0]["artist"] == "Broken"
        assert "navidrome down" in job["failures"][0]["error"]

    def test_only_missing_skips_covered_artists(self, monkeypatch):
        from services.popularity import essential_coverage_service as cov

        self._fake_coverage(
            monkeypatch,
            [
                {"artist": "Covered", "reason": cov.REASON_HAS_COLLECTION,
                 "has_collection": True},
                {"artist": "Gap", "reason": cov.REASON_NOT_VISITED,
                 "has_collection": False},
            ],
        )
        attempted: list[str] = []
        import services.popularity.stages.finalise_stage as fs

        monkeypatch.setattr(
            fs, "_sync_essential_playlist",
            lambda artist, **k: attempted.append(artist) or True,
        )

        job = dict(id="j4", status="pending", skipped_reasons={}, failures=[])
        svc._persist(job)
        svc._worker(job, only_missing=True, dry_run=True)
        assert attempted == ["Gap"]

    def test_the_terminal_state_always_lands(self, monkeypatch):
        """A worker serving the status poll must see WHY it failed."""
        from services.popularity import essential_coverage_service as cov

        def boom(**k):
            raise RuntimeError("db down")

        monkeypatch.setattr(cov, "build_coverage_report", boom)

        job = dict(
            id="j5", status="pending", skipped_reasons={}, failures=[]
        )
        svc._persist(job)
        svc._worker(job, only_missing=True, dry_run=False)

        recorded = svc.get_job("j5")
        assert recorded["status"] == "error"
        assert "db down" in (recorded["error"] or "")
