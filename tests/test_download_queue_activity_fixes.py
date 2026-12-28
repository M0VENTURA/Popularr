"""Download-queue log fixes.

Reported from the activity log: ``downloading=15`` stayed saturated while
``check_completed_downloads`` passed its 60 s budget and deferred the same tail
every pass, the maintenance hooks timed out at 120 s, and each Postgres restart
logged one failed claim per fetched row.
"""

from __future__ import annotations

import os
import time
from datetime import datetime

import pytest


@pytest.fixture(autouse=True)
def _reset_completion_rotation_state():
    import services.downloads.download_completion_service as dcs

    dcs._LAST_COMPLETION_CHECKED_AT.clear()
    yield
    dcs._LAST_COMPLETION_CHECKED_AT.clear()


class _Row:
    def __init__(self, mapping):
        self._mapping = mapping


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _Session:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, statement, params=None):
        return _Result(self._rows)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestCompletionUsesOneTransferSnapshot:
    def test_fetches_active_transfers_once_and_syncs_progress_first(self, monkeypatch):
        import api_clients.slskd_http as slskd_http
        import db.repositories.queue as queue_repo
        import services.downloads.download_completion_service as dcs
        import services.downloads.download_scan_service as scan_svc
        import services.downloads.slskd_service as slskd_service

        calls: list[tuple] = []
        rows = [_Row({"id": 7, "status": "downloading", "found_filename": "Artist/track.flac"})]
        transfers = [
            {
                "id": "t1",
                "username": "peer",
                "filename": "Artist/track.flac",
                "localFilePath": "/downloads/Artist/track.flac",
                "state": "Completed, Succeeded",
            }
        ]

        class _FakeSlskd:
            def get_active_downloads(self, timeout=None):
                calls.append(("active", timeout))
                return list(transfers)

            def get_completed_transfers(self):  # pragma: no cover - must not run
                calls.append(("completed_transfers_called",))
                return []

            @staticmethod
            def is_success_state(state):
                return str(state) == "Completed, Succeeded"

        monkeypatch.setattr(dcs, "_reconcile_stale_moving", lambda: {})
        monkeypatch.setattr(dcs, "_db_now_naive", lambda: datetime.now())
        monkeypatch.setattr(queue_repo, "get_queue_status_counts", lambda: {"downloading": 1})
        monkeypatch.setattr(slskd_http, "get_slskd_client", lambda: object())
        monkeypatch.setattr(slskd_service, "SlskdService", lambda http_client=None: _FakeSlskd())
        monkeypatch.setattr(scan_svc, "resolve_downloads_dir", lambda: "/downloads")
        monkeypatch.setattr(dcs, "db_session", lambda: _Session(rows))
        monkeypatch.setattr(
            dcs,
            "_sync_download_progress",
            lambda active, downloading: calls.append(("sync", len(active), len(downloading))),
        )
        monkeypatch.setattr(
            dcs,
            "_scan_download_filesystem",
            lambda directory: calls.append(("fs_scan",)) or [],
        )

        captured: dict = {}

        def _collect(slskd_arg, downloads_dir, fs_files=None, **kwargs):
            captured["transfers"] = kwargs.get("transfers")
            calls.append(("collect", kwargs.get("transfers")))
            return {}

        monkeypatch.setattr(dcs, "_collect_slskd_completed_map", _collect)
        monkeypatch.setattr(dcs, "_load_claimed_files", lambda: set())
        monkeypatch.setattr(
            dcs,
            "_process_single_downloading_item",
            lambda *a, **k: calls.append(("process",)),
        )
        dcs._LAST_COMPLETION_CHECKED_AT.clear()

        stats = dcs.check_completed_downloads()

        assert stats["downloading_items"] == 1
        active_calls = [c for c in calls if c[0] == "active"]
        assert len(active_calls) == 1, "transfers/downloads was requested more than once"
        assert active_calls[0][1] is not None, "slow slskd call needs a bounded timeout"
        assert not [c for c in calls if c[0] == "completed_transfers_called"]
        sync_index = calls.index(("sync", 1, 1))
        fs_index = calls.index(("fs_scan",))
        assert sync_index < fs_index, "progress must be synced before the filesystem walk"
        assert captured["transfers"] == transfers


class TestDeferredItemsRotate:
    def test_a_budget_limited_pass_does_not_process_the_same_tail_forever(
        self, monkeypatch
    ):
        import api_clients.slskd_http as slskd_http
        import db.repositories.queue as queue_repo
        import services.downloads.download_completion_service as dcs
        import services.downloads.download_scan_service as scan_svc

        rows = [
            _Row({"id": 1, "status": "downloading"}),
            _Row({"id": 2, "status": "downloading"}),
            _Row({"id": 3, "status": "downloading"}),
        ]
        monkeypatch.setattr(dcs, "_COMPLETION_PASS_BUDGET_SECONDS", 0.01)
        monkeypatch.setattr(dcs, "_reconcile_stale_moving", lambda: {})
        monkeypatch.setattr(dcs, "_db_now_naive", lambda: datetime.now())
        monkeypatch.setattr(queue_repo, "get_queue_status_counts", lambda: {"downloading": 3})
        monkeypatch.setattr(slskd_http, "get_slskd_client", lambda: None)
        monkeypatch.setattr(scan_svc, "resolve_downloads_dir", lambda: "/downloads")
        monkeypatch.setattr(dcs, "_scan_download_filesystem", lambda directory: [])
        monkeypatch.setattr(dcs, "_collect_slskd_completed_map", lambda *a, **k: {})
        monkeypatch.setattr(dcs, "_load_claimed_files", lambda: set())
        monkeypatch.setattr(dcs, "db_session", lambda: _Session(rows))

        processed: list[int] = []

        def _fake_process(item, **kwargs):
            processed.append(item["id"])
            time.sleep(0.02)

        monkeypatch.setattr(dcs, "_process_single_downloading_item", _fake_process)
        dcs._LAST_COMPLETION_CHECKED_AT.clear()

        first = dcs.check_completed_downloads()
        assert processed == [1]
        assert first["deferred"] == 2

        processed.clear()
        second = dcs.check_completed_downloads()
        assert processed == [2], "the next pass must start with a deferred item"
        assert second["deferred"] == 2


class TestWaitForTransferFileUsesPassIndex:
    def test_index_lookup_avoids_os_walk(self, monkeypatch, tmp_path):
        import services.downloads.download_completion_service as dcs
        import services.infrastructure.filesystem_service as fs_service

        target = tmp_path / "Artist" / "01 - Song.flac"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"x")
        fs_files = [{"full_path": str(target), "rel_path": "Artist/01 - Song.flac"}]
        fs_index = dcs._build_download_index(fs_files)

        monkeypatch.setattr(dcs, "_monitored_downloads_dir", lambda: str(tmp_path))
        monkeypatch.setattr(
            fs_service, "resolve_original_archive_dir", lambda: str(tmp_path / "archive")
        )

        def _unexpected_walk(*args, **kwargs):
            raise AssertionError("completion pass walked the download tree per item")

        monkeypatch.setattr(dcs.os, "walk", _unexpected_walk)

        found = dcs._wait_for_transfer_file(
            "OtherPeer/Artist/01 - Song.flac",
            "",
            fs_files=fs_files,
            fs_index=fs_index,
        )
        assert found == str(target)


class TestMetadataReadCache:
    def test_same_file_is_only_tag_read_once_until_it_changes(self, monkeypatch):
        import helpers.metadata_reader as reader

        calls = {"n": 0}

        def _fake_flac(path):
            calls["n"] += 1
            return {"title": f"T{calls['n']}", "artist": "Artist", "album": "Album"}

        monkeypatch.setattr(reader, "get_metadata_config", lambda: {"enabled": True, "enable_flac": True})
        monkeypatch.setattr(reader, "_read_flac_metadata", _fake_flac)
        reader._METADATA_CACHE.clear()

        path = os.path.join(os.path.dirname(__file__), "_tmp_metadata_cache.flac")
        try:
            with open(path, "wb") as fh:
                fh.write(b"1234")

            first = reader.read_mp3_metadata(path)
            second = reader.read_mp3_metadata(path)
            assert calls["n"] == 1, "repeat metadata read must come from the cache"
            assert first == second

            with open(path, "ab") as fh:
                fh.write(b"5678")
            third = reader.read_mp3_metadata(path)
            assert calls["n"] == 2, "changed file size/mtime must invalidate the cache"
            assert third["title"] == "T2"
        finally:
            reader._METADATA_CACHE.clear()
            try:
                os.remove(path)
            except OSError:
                pass


class TestCleanupAlternatesHeavyStages:
    def test_both_due_runs_discovery_then_auto_delete_next_pass(self, monkeypatch):
        from services.downloads import cleanup_engine_service as ces
        import db.engine

        monkeypatch.setattr(ces, "_discovery_last_run_at", 0.0)
        monkeypatch.setattr(ces, "_auto_delete_last_run_at", 0.0)
        monkeypatch.setattr(ces, "_CLEANUP_DISCOVERY_MIN_INTERVAL_SECONDS", 300)
        monkeypatch.setattr(db.engine, "is_db_outage_active", lambda: False)
        monkeypatch.setattr(
            "services.navidrome.import_gate.is_import_running", lambda: False
        )

        order: list[str] = []
        monkeypatch.setattr(
            "services.downloads.download_scan_service.discover_files",
            lambda: order.append("discover") or {
                "stats": {"scanned": 1, "queued": 0, "already_in_queue": 1}
            },
        )
        monkeypatch.setattr(
            "services.downloads.download_folder_service.auto_delete_imported_folders",
            lambda: order.append("auto") or 0,
        )

        ces.cleanup_stale_downloads()
        assert order == ["discover"]

        ces.cleanup_stale_downloads()
        assert order == ["discover", "auto"], (
            "auto-delete must take the next pass rather than stacking with discovery"
        )

    def test_cleanup_skips_while_database_outage_is_active(self, monkeypatch):
        from services.downloads import cleanup_engine_service as ces
        import db.engine

        monkeypatch.setattr(ces, "_discovery_last_run_at", 0.0)
        monkeypatch.setattr(ces, "_auto_delete_last_run_at", 0.0)
        monkeypatch.setattr(db.engine, "is_db_outage_active", lambda: True)

        called: list[str] = []
        monkeypatch.setattr(
            "services.downloads.download_scan_service.discover_files",
            lambda: called.append("discover") or {"stats": {}},
        )
        monkeypatch.setattr(
            "services.downloads.download_folder_service.auto_delete_imported_folders",
            lambda: called.append("auto") or 0,
        )

        result = ces.cleanup_stale_downloads()
        assert called == []
        assert result["skipped"] == "database unavailable"

    def test_auto_delete_is_deferred_while_import_runs(self, monkeypatch):
        from services.downloads import cleanup_engine_service as ces
        import db.engine

        monkeypatch.setattr(ces, "_discovery_last_run_at", time.time())
        monkeypatch.setattr(ces, "_auto_delete_last_run_at", 0.0)
        monkeypatch.setattr(db.engine, "is_db_outage_active", lambda: False)
        monkeypatch.setattr(
            "services.navidrome.import_gate.is_import_running", lambda: True
        )

        called: list[str] = []
        monkeypatch.setattr(
            "services.downloads.download_folder_service.auto_delete_imported_folders",
            lambda: called.append("auto") or 0,
        )

        ces.cleanup_stale_downloads()
        assert called == [], "disk-wide auto-delete must wait out a Navidrome import"


class TestARealSearchResponseResetsEmptySearchPause:
    def test_non_empty_response_resets_the_streak_and_pause(self):
        import inspect

        import services.downloads.download_pipeline_service as pipeline

        pipeline.reset_empty_search_streak()
        try:
            for _ in range(pipeline._EMPTY_STREAK_LIMIT):
                pipeline._bump_empty_streak(False)
            assert pipeline._empty_search_pause_until > time.time()

            pipeline._bump_empty_streak(True)
            assert pipeline._empty_search_streak == 0
            assert pipeline._empty_search_pause_until == 0.0
        finally:
            pipeline.reset_empty_search_streak()

        source = inspect.getsource(pipeline.process_queue_item)
        assert "_bump_empty_streak(True)" in source.split("if not best:", 1)[0], (
            "a search that returned candidates must reset the empty-search streak"
        )


class TestReaperRunsBeforeBlindStuckReset:
    def test_reaper_precedes_cleanup_stuck_items(self):
        from services.queue import queue_orchestrator as orch

        order = [(c.module, c.function) for c in orch.MAINTENANCE_CANDIDATES]
        assert order.index(
            ("services.downloads.slskd_reaper_service", "reap_stalled_transfers")
        ) < order.index(
            ("services.queue.queue_cleanup_service", "cleanup_stuck_items")
        ), "the reaper needs the owning 'downloading' row still present"


class TestQueueBatchStopsOnDatabaseOutage:
    def test_batch_short_circuits_before_claiming_rows(self, monkeypatch):
        import db.engine
        import services.queue.queue_orchestrator as orch

        monkeypatch.setattr(db.engine, "is_db_outage_active", lambda: True)
        called: list[str] = []
        monkeypatch.setattr(
            orch,
            "_available_in_flight_slots",
            lambda max_in_flight: called.append("slots") or 1,
        )

        payload, status = orch.process_next_batch(use_cycle_lock=False)

        assert status == 503
        assert payload.get("db_outage") is True
        assert called == []

    def test_unclaimable_row_reports_outage_when_breaker_is_open(self, monkeypatch):
        import db.engine
        import services.queue.queue_orchestrator as orch

        monkeypatch.setattr(orch, "_claim_item", lambda item: None)
        monkeypatch.setattr(db.engine, "is_db_outage_active", lambda: True)

        payload, status = orch.process_queue_item({"id": 9, "status": "queued"})

        assert status == 503
        assert payload.get("db_outage") is True
