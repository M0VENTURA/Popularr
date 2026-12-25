"""Heartbeat quiet-time correctness + the stall watchdog.

THE BUG (unified_scan (16).log): 1,239 heartbeat lines over 51 minutes, EVERY
one reading ``quiet_seconds=15.0``, while six albums sat frozen for up to 17
hours. ``_run`` reset ``_last_progress`` after every emit, so the quiet clock
restarted at each heartbeat instead of measuring time since real progress.
"""

from __future__ import annotations

import time

import pytest

from helpers import scan_log


@pytest.fixture
def events(monkeypatch):
    captured = []

    def _capture(event, message, **context):
        captured.append((event, message, context))

    monkeypatch.setattr(scan_log, "log_event", _capture)
    return captured


class TestQuietNeverResetsOnEmit:
    def test_quiet_grows_past_the_heartbeat_interval(self, events):
        hb = scan_log.ScanHeartbeat(interval=1.0, activity="checking tracks")
        hb.start()
        time.sleep(2.4)
        hb.stop()

        heartbeats = [c for e, _m, c in events if e == "scan.heartbeat"]
        assert heartbeats, "no heartbeat was emitted"
        quiets = [float(c["quiet_seconds"]) for c in heartbeats]
        assert max(quiets) >= 1.8, (
            "quiet_seconds never grew past one interval — the emit reset the "
            f"clock again: {quiets}"
        )
        assert quiets == sorted(quiets), f"quiet must be monotonic: {quiets}"


class TestStopCallback:
    def test_on_stop_runs_exactly_once(self, events):
        calls = []
        hb = scan_log.ScanHeartbeat(
            interval=1.0, activity="checking tracks",
            on_stop=lambda: calls.append(1),
        )
        hb.start()
        hb.stop()
        hb.stop()
        assert calls == [1], "the end-of-scan summary must not run twice"

    def test_a_failing_on_stop_does_not_escape(self, events):
        def _boom():
            raise RuntimeError("stats unavailable")

        hb = scan_log.ScanHeartbeat(interval=1.0, activity="checking tracks",
                                    on_stop=_boom)
        hb.start()
        hb.stop()  # must not raise


class TestStallWatchdog:
    def test_warns_once_at_the_warn_threshold(self, events):
        hb = scan_log.ScanHeartbeat(
            interval=1.0, activity="checking tracks",
            stall_warn_seconds=1.2, stall_cancel_seconds=30,
        )
        hb.start()
        time.sleep(2.2)
        hb.stop()

        warnings = [c for e, _m, c in events if e == "scan.stall_warning"]
        assert len(warnings) == 1, f"expected exactly one warning: {warnings}"
        assert warnings[0]["activity"].startswith(("checking", "still", "waiting"))

    def test_warning_dumps_the_blocking_stack(self, events):
        hb = scan_log.ScanHeartbeat(
            interval=1.0, activity="checking tracks",
            stall_warn_seconds=1.2, stall_cancel_seconds=30,
        )
        hb.start()
        time.sleep(2.2)
        hb.stop()
        assert any(e == "scan.stall_stack" for e, _m, _c in events), (
            "a stall must dump the stuck thread's frame"
        )

    def test_cancel_calls_back_once_and_stops(self, events):
        calls = []
        hb = scan_log.ScanHeartbeat(
            interval=1.0, activity="checking tracks",
            stall_warn_seconds=1.1, stall_cancel_seconds=1.6,
            on_stall_cancel=lambda label: calls.append(label),
        )
        hb.start()
        time.sleep(2.8)
        hb.stop()

        assert len(calls) == 1, f"cancel callback fired {len(calls)} times"
        assert any(e == "scan.stalled" for e, _m, _c in events)

    def test_touch_resets_the_stall_state(self, events):
        hb = scan_log.ScanHeartbeat(
            interval=1.0, activity="checking tracks",
            stall_warn_seconds=1.2, stall_cancel_seconds=30,
        )
        hb._warned = True
        hb.touch()
        assert hb._warned is False, "real progress must re-arm the stall warning"

    def test_dump_stacks_names_the_current_thread(self):
        tops = scan_log.ScanHeartbeat.dump_stacks()
        import threading

        assert any(threading.current_thread().name in t for t in tops), tops


class TestCoverPassKeepsTheScanAlive:
    def test_cover_pass_progress_touches_the_scan_heartbeat(self, monkeypatch):
        from services.popularity import scan_stage_runner as runner

        touches: list[int] = []

        def _fake_detect(
            album, artist, tracks, conn=None, force=False,
            recording_details=None, on_activity=None,
        ):
            if on_activity is not None:
                on_activity()
            return []

        monkeypatch.setattr(runner, "detect_covers_for_album", _fake_detect)
        monkeypatch.setattr(runner, "get_feature", lambda *a, **k: True)

        runner._run_album_cover_detection(
            artist="Various Artists",
            album="Battlefield Vietnam",
            tracks=[{"id": "t1", "title": "War", "artist": "Various Artists"}],
            options={"_scan_activity": lambda: touches.append(1)},
        )

        assert touches, "cover detection progress must touch the scan heartbeat"

    def test_a_detector_without_the_activity_hook_still_runs(self, monkeypatch):
        from services.popularity import scan_stage_runner as runner

        def _fake_detect(album, artist, tracks, conn=None, force=False,
                         recording_details=None):
            return []

        monkeypatch.setattr(runner, "detect_covers_for_album", _fake_detect)
        monkeypatch.setattr(runner, "get_feature", lambda *a, **k: True)

        result = runner._run_album_cover_detection(
            artist="Artist",
            album="Album",
            tracks=[{"id": "t1", "title": "Song", "artist": "Artist"}],
            options={"_scan_activity": lambda: None},
        )

        assert result == set()
