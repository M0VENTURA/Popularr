"""Cold-path optimisations derived from the 2026-12-18 unified scan log."""

from __future__ import annotations

import time

import pytest

from helpers import scan_log
from services.downloads import download_pipeline_service as pipeline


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
        assert [c for c, _ in seen] == [60.0, 120.0, 300.0, 900.0, 900.0]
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
