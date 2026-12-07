"""The CSV export must not build its rows in memory, nor race a genre apply."""

from __future__ import annotations

import inspect
import time

from services.popularity import popularity_report_export_service as export
from services.popularity import popularity_report_service as svc


def test_the_export_streams_rows_instead_of_materialising_them():
    body = inspect.getsource(svc.build_popularity_report)
    assert "stream_results" in body, "the row cursor must be server-side"
    assert "yield_per" in body
    assert ".mappings()\n            .all()" not in body, (
        "materialising every row is what killed Postgres beside a genre apply"
    )


def test_the_export_takes_the_catalogue_lock():
    body = inspect.getsource(export._worker)
    assert "catalogue_mutation_lock" in body
    assert "popularity_export" in body


def test_a_held_lock_reports_blocked(monkeypatch):
    calls = {"built": 0}

    monkeypatch.setattr(
        "services.popularity.popularity_report_service.build_collection_popularity_report",
        lambda: calls.__setitem__("built", calls["built"] + 1) or "x",
    )
    monkeypatch.setattr(svc, "playlist_index_has_entries", lambda: True, raising=False)

    import services.catalogue_mutation_lock as lock

    class _Held:
        def __enter__(self):
            return False

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(lock, "catalogue_mutation_lock", lambda *a, **k: _Held())

    started = export.create_report_job()

    # ⚠️ POLL THE JOB, NOT THE SNAPSHOT ``create_report_job`` RETURNED.
    # ``_view`` copies the dict, so the returned object keeps whatever status it
    # had at call time. This test only used to pass because the worker thread
    # happened to finish before the copy was taken: the worker is dispatched
    # asynchronously, so the snapshot is usually "running". Wait for the LIVE
    # job to reach a terminal state instead, and allow for the worker being
    # slow to be scheduled.
    for _ in range(200):
        job = export.get_report_job(started["id"]) or {}
        if job.get("status") in {"blocked", "done", "error"}:
            break
        time.sleep(0.05)

    assert job["status"] == "blocked"
    assert "retry the export" in job["error"]
    assert calls["built"] == 0, "a blocked export must not read the library"
