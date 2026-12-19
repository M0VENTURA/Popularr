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


def test_the_export_is_not_gated_by_the_catalogue_lock():
    body = inspect.getsource(export._worker)
    assert "catalogue_mutation_lock" not in body, (
        "the read-only collection export must run even while an import/rating/"
        "genre job holds the catalogue mutation lock"
    )


def test_a_held_lock_does_not_stop_the_export(monkeypatch, tmp_path):
    calls = {"built": 0}
    from services.infrastructure import job_store

    monkeypatch.setattr(job_store, "exports_root", lambda: str(tmp_path))
    monkeypatch.setattr(
        export, "_export_dir", lambda job_id: str(tmp_path / f"report-{job_id}")
    )
    monkeypatch.setattr(
        "services.popularity.popularity_report_service.build_collection_popularity_report",
        lambda: calls.__setitem__("built", calls["built"] + 1) or "artist,title\nA,One\n",
    )
    monkeypatch.setattr(svc, "playlist_index_has_entries", lambda: True, raising=False)
    monkeypatch.setattr(svc, "ensure_playlist_index", lambda: None, raising=False)
    monkeypatch.setattr(svc, "popularity_report_filename", lambda: "report.csv", raising=False)

    import services.catalogue_mutation_lock as lock

    class _Held:
        def __enter__(self):
            return False

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(lock, "catalogue_mutation_lock", lambda *a, **k: _Held())

    started = export.create_report_job()

    # Poll the LIVE job, not the snapshot create_report_job returned.
    for _ in range(200):
        job = export.get_report_job(started["id"]) or {}
        if job.get("status") in {"blocked", "done", "error"}:
            break
        time.sleep(0.05)

    assert job["status"] == "done", job
    assert calls["built"] == 1, "the export must still read the library"
    assert job.get("download_url")
