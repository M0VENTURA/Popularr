"""Cold-path optimisations derived from the 2026-12-18 unified scan log."""

from __future__ import annotations

import time

import pytest

from helpers import scan_log
from services.downloads import download_pipeline_service as pipeline


class TestListenBrainzTagBatchFailure:
    def test_failed_batch_still_marks_every_requested_mbid_answered(self):
        from services.popularity.scan_stage_runner import (
            _complete_lb_tag_batch_results,
        )

        mbids = ["mb-1", "mb-2", "mb-3"]
        completed = _complete_lb_tag_batch_results(mbids, {})

        assert completed == {"mb-1": [], "mb-2": [], "mb-3": []}, (
            "missing keys make track_stage issue one ListenBrainz request per "
            "track after the album batch already failed"
        )

    def test_partial_batch_results_keep_tags_and_fill_missing_mbids(self):
        from services.popularity.scan_stage_runner import (
            _complete_lb_tag_batch_results,
        )

        completed = _complete_lb_tag_batch_results(
            ["mb-1", "mb-2"],
            {"mb-1": [{"tag": "metal", "count": 3}]},
        )

        assert completed["mb-1"] == [{"tag": "metal", "count": 3}]
        assert completed["mb-2"] == []

    def test_batch_failure_paths_use_the_completer(self):
        import inspect

        from services.popularity import scan_stage_runner

        source = inspect.getsource(scan_stage_runner.run_scan)
        assert "get_recording_tags_batch(_lb_tag_mbids)" in source
        assert source.count("_complete_lb_tag_batch_results(") >= 2, (
            "both the normal and failure paths must mark requested MBIDs answered"
        )


class TestCircuitBreakerLadder:
    def test_cooldown_grows_and_repeats_are_not_logged_as_new_openings(
        self, monkeypatch
    ):
        import api_clients.musicbrainz_http as mbhttp

        monkeypatch.setattr(mbhttp, "_CIRCUIT_OPEN_UNTIL", 0.0)
        monkeypatch.setattr(mbhttp, "_CIRCUIT_LEVEL", 0)
        monkeypatch.setattr(mbhttp, "_CIRCUIT_LAST_WARNING_AT", 0.0)
        monkeypatch.setattr(mbhttp, "_CIRCUIT_OPEN_COUNT", 0)

        seen = []
        with mbhttp._CIRCUIT_LOCK:
            for _ in range(5):
                _until, cooldown, should_warn, _count = mbhttp._open_circuit_locked()
                seen.append((cooldown, should_warn))
        ladder = [float(x) for x in mbhttp._CIRCUIT_BACKOFF_SECONDS]
        assert ladder == sorted(ladder) and len(set(ladder)) == len(ladder)
        expected = [ladder[min(i, len(ladder) - 1)] for i in range(5)]
        assert [c for c, _ in seen] == expected
        assert seen[0][1] is True
        assert seen[1][1] is False, "repeated opens within the window must stay quiet"


class TestHeartbeatThrottling:
    def test_repeat_heartbeats_back_off_when_quiet_grows(self):
        hb = scan_log.ScanHeartbeat(interval=15.0, activity="checking tracks")
        assert hb._heartbeat_interval_for(20) == 15.0
        assert hb._heartbeat_interval_for(90) == 60.0
        assert hb._heartbeat_interval_for(400) == 120.0
        assert hb._heartbeat_interval_for(1000) == 300.0

    def test_stall_dump_is_one_aggregated_event(self, monkeypatch):
        events = []
        monkeypatch.setattr(
            scan_log, "log_event",
            lambda event, message, **context: events.append((event, message, context)),
        )
        tops = scan_log.ScanHeartbeat.dump_stacks()
        assert tops
        assert [e for e, _m, _c in events] == ["scan.stall_stack"]
        assert events[0][2]["blocked"] >= 1


class TestQueueRetryEscalation:
    @pytest.fixture(autouse=True)
    def _reset(self):
        pipeline.reset_empty_search_streak()
        yield
        pipeline.reset_empty_search_streak()

    def test_empty_search_pause_escalates_after_the_window_expires(self):
        for _ in range(pipeline._EMPTY_STREAK_LIMIT):
            pipeline._bump_empty_streak(False)
        assert pipeline._empty_search_pause_level == 1

        pipeline._empty_search_pause_until = time.time() - 1
        pipeline._bump_empty_streak(False)
        assert pipeline._empty_search_pause_level == 2
        assert pipeline._empty_search_pause_until > time.time()

    def test_no_result_branch_uses_progressive_item_retry_not_fixed_park(self):
        import inspect

        src = inspect.getsource(pipeline.process_queue_item)
        branch = src.split("if not all_results:", 1)[1]
        head = branch[: branch.index("return {\"success\": False, \"status\": \"no_results\"}")]
        assert "_schedule_search_retry(" in head
        assert "_park_behind_search_breaker(" not in head


class TestCatalogueLockDiagnostics:
    def test_holder_metadata_records_thread_and_caller(self, tmp_path, monkeypatch):
        import services.catalogue_mutation_lock as lock

        monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
        monkeypatch.setattr(lock, "_lock_path", lambda: str(tmp_path / "cat.lock"))
        lock._write_meta("test-job")
        status = lock.catalogue_lock_status()
        assert status["held"] is True
        assert status["job"] == "test-job"
        with open(lock._meta_path(), encoding="utf-8") as handle:
            import json

            payload = json.load(handle)
        assert payload["thread"]
        assert payload["caller"]
