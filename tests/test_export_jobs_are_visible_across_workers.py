"""An export job must be readable from ANY hypercorn worker.

Reported: the Config page's popularity export finished, but the download link
answered ``{"error":"Report not ready"}`` and retrying never helped.

Root cause: ``_JOBS`` is a module global, and the app runs 4 hypercorn worker
processes.  ``POST /start`` created the job in one worker; the ``GET
/download`` request was usually served by a different one, whose registry had
never heard of the job — while the finished CSV sat on disk.

These tests pin the fix: every job writes a ``job_store`` sidecar, and readers
fall back to it.  Separate PROCESSES are simulated by clearing the module
registry, which is exactly what a different worker amounts to.
"""

from __future__ import annotations

import os
import threading

import pytest

from services.infrastructure import job_store
from services.popularity import popularity_report_export_service as report_svc


@pytest.fixture(autouse=True)
def isolated_export_root(tmp_path, monkeypatch):
    """Keep every job directory inside tmp, never the real system temp dir."""
    monkeypatch.setattr(job_store, "exports_root", lambda: str(tmp_path))
    monkeypatch.setattr(report_svc, "_export_dir", lambda job_id: str(tmp_path / f"report-{job_id}"))
    yield


class _InlineThread:
    """Run the worker synchronously so the job is terminal when created."""

    def __init__(self, *args, **kwargs):
        self.target = kwargs.get("target") or (args[0] if args else None)
        self.args = kwargs.get("args") or ()

    def start(self):
        self.target(*self.args)


@pytest.fixture()
def finished_job(monkeypatch):
    monkeypatch.setattr(report_svc.threading, "Thread", _InlineThread)
    monkeypatch.setattr(
        "services.popularity.popularity_report_service.build_collection_popularity_report",
        lambda: "artist,title\nA,One\nB,Two\n",
    )
    monkeypatch.setattr(
        "services.popularity.popularity_report_service.ensure_playlist_index", lambda: None
    )
    monkeypatch.setattr(
        "services.popularity.popularity_report_service.playlist_index_has_entries",
        lambda: True,
        raising=False,
    )
    monkeypatch.setattr(
        "services.popularity.popularity_report_service.popularity_report_filename",
        lambda: "popularity.csv",
    )
    job = report_svc.create_report_job()
    assert job["status"] == "done"
    yield job
    report_svc._JOBS.clear()


def _forget_everything_this_process_knows():
    """Simulate a request landing on a DIFFERENT worker process."""
    report_svc._JOBS.clear()
    job_store._last_write.clear()


def _read_record(directory: str):
    """Read a sidecar straight from disk, bypassing the id→dir convention."""
    import json

    with open(job_store.record_path(directory), encoding="utf-8") as handle:
        return json.load(handle)


class TestTheReportSurvivesAWorkerSwitch:
    def test_the_download_resolves_on_another_worker(self, finished_job):
        _forget_everything_this_process_knows()

        found = report_svc.report_file(finished_job["id"])
        assert found is not None, "a worker that did not run the export must find it"
        path, filename = found
        assert filename == "popularity.csv"
        assert os.path.isfile(path)
        with open(path, encoding="utf-8") as handle:
            assert "A,One" in handle.read()

    def test_the_status_resolves_on_another_worker(self, finished_job):
        _forget_everything_this_process_knows()

        job = report_svc.get_report_job(finished_job["id"])
        assert job is not None
        assert job["status"] == "done"
        assert job["download_url"].endswith(finished_job["id"])

    def test_the_dashboard_latest_resolves_on_another_worker(self, finished_job):
        _forget_everything_this_process_knows()

        latest = report_svc.latest_completed_job()
        assert latest is not None
        assert latest["id"] == finished_job["id"]

    def test_an_unknown_job_still_has_nothing(self):
        _forget_everything_this_process_knows()
        assert report_svc.report_file("does-not-exist") is None
        assert report_svc.get_report_job("does-not-exist") is None


class TestThePlaylistZipSurvivesAWorkerSwitch:
    def test_the_download_resolves_on_another_worker(self, tmp_path, monkeypatch):
        from services.playlists import playlist_export_service as zip_svc

        monkeypatch.setattr(job_store, "exports_root", lambda: str(tmp_path))
        audio = tmp_path / "song.mp3"
        audio.write_bytes(b"not really audio")
        tracks = [{"file_path": str(audio), "title": "Song", "artist": "Artist"}]

        # The worker is dispatched with asyncio.to_thread; run it inline.
        monkeypatch.setattr(zip_svc, "_build_export_entries", lambda n, t: (
            [{"file_path": str(audio), "arcname": "Artist - Song.mp3"}],
            [],
        ))

        class _Loop:
            def create_task(self, coro):
                coro.close()
                return None

        monkeypatch.setattr(zip_svc.asyncio, "get_running_loop", lambda: _Loop())

        job = zip_svc.create_export_job("Playlist", tracks)
        # Run the worker directly (the stub loop discarded the scheduled task).
        zip_svc._export_worker(job)

        zip_svc._JOBS.clear()
        job_store._last_write.clear()

        seen = zip_svc.get_export_job(job["id"])
        assert seen is not None, "another worker must see the finished ZIP"
        assert seen["status"] == "done"
        assert os.path.isfile(seen["zip_path"])
        assert "entries" not in seen, "the internal entry list must not be recorded"


class TestTheRecordIsAtomicAndBounded:
    def test_progress_writes_are_throttled_but_terminal_writes_always_land(self, tmp_path):
        job = {"id": "abc", "status": "running", "done": 0, "created": 1.0}
        directory = str(tmp_path / "job")

        assert job_store.persist_job(job, directory, min_interval=60.0) is True
        # Inside the interval: no write, so a big playlist is not rewritten
        # hundreds of times.
        assert job_store.persist_job({**job, "done": 1}, directory, min_interval=60.0) is False
        # A terminal state passes min_interval=0 and must land regardless.
        assert job_store.persist_job(
            {**job, "status": "done"}, directory, min_interval=0.0
        ) is True

    def test_no_temp_file_is_left_behind(self, tmp_path):
        directory = str(tmp_path / "job2")
        job_store.persist_job({"id": "xyz", "status": "done"}, directory)
        leftovers = [n for n in os.listdir(directory) if n.endswith(".tmp")]
        assert leftovers == [], "atomic writes must not leave a partial file"

    def test_concurrent_writers_never_corrupt_the_record(self, tmp_path):
        directory = str(tmp_path / "job3")
        errors = []

        def _write(index):
            try:
                job_store.persist_job(
                    {"id": "race", "status": "running", "done": index}, directory
                )
            except Exception as exc:  # pragma: no cover - must never happen
                errors.append(exc)

        threads = [threading.Thread(target=_write, args=(i,)) for i in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        record = _read_record(directory)
        assert record is not None, "a torn write must never leave invalid JSON"
        assert record["id"] == "race"
