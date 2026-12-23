"""MusicBrainz 503 handling: durable cover retry queue + lock discipline."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from services.enrichment import cover_detector_impl as impl
from services.enrichment import cover_retry_queue as crq


@pytest.fixture(autouse=True)
def _clean_cover_retry_queue():
    crq.release_rescan_hold()
    try:
        crq._ensure_table()
        from db.engine import db_session

        with db_session() as session:
            session.execute(text("DELETE FROM cover_retry_queue"))
    except Exception:
        pass
    yield
    crq.release_rescan_hold()


def _recording(rec_id: str, artist: str, date: str = "1990-01-01", title: str = "Song"):
    return {
        "id": rec_id,
        "title": title,
        "first-release-date": date,
        "artist-credit": [{"artist": {"id": "a-" + rec_id, "name": artist}}],
        "work-relation-list": [{"type": "performance", "work": {"id": "work-1"}}],
        "releases": [],
    }


class _OutageMB:
    """One work answers, every other lookup is "dropped" (counter bumped)."""

    def __init__(self, drops: dict, bump: bool = True):
        self._drops = drops
        self._bump = bump
        self.browses = 0

    def browse_work_recordings(self, work_id, inc=None, limit=100, offset=0):
        self.browses += 1
        if offset == 0:
            return [_recording("rec-orig", "The Original", "1980-01-01")]
        return []

    def get_recording(self, mbid, inc=None):
        return _recording("rec-orig", "The Original", "1980-01-01")

    def get_work(self, work_id, inc=None):
        return {"id": work_id, "title": "Song", "relations": []}

    def get_artist(self, artist_id, inc=None):
        return {"id": artist_id, "relations": []}

    def search_recordings(self, query, limit=10):
        if self._bump:
            self._drops["n"] += 8
        return []

    def lookup_by_isrc(self, *a, **k):
        return []


class TestOpenCircuitAndPartialPass:
    def test_partial_pass_records_confirmed_hit_but_defers_destructive_side_effects(
        self, monkeypatch
    ):
        import api_clients.musicbrainz_http as mbhttp

        drops = {"n": 0}
        monkeypatch.setattr(mbhttp, "circuit_drop_count", lambda: drops["n"])
        # The break happens during the pass (open breaker test below covers an
        # already-open circuit at start).
        monkeypatch.setattr(mbhttp, "circuit_remaining_seconds", lambda: 0.0)
        monkeypatch.setattr(mbhttp, "circuit_reset_at", lambda: 0.0)

        det = impl.CoverDetector(db_connection=None)
        det.mb = _OutageMB(drops)
        det._load_cover_checked_map = lambda ids: {}

        applied: list[dict] = []
        cleared: list[int] = []
        file_writes: list[str] = []
        stamped: list[bool] = []

        monkeypatch.setattr(
            impl,
            "apply_cover_metadata_batch",
            lambda conn, ups: applied.extend(ups) or [u["track_id"] for u in ups],
        )
        det._clear_unconfirmed_verdicts = lambda *a, **k: cleared.append(1)
        det._update_file_metadata = lambda path, *a, **k: file_writes.append(path) or True
        det._persist_checked = lambda *a, **k: stamped.append(True)

        tracks = [
            {
                "id": "t1", "title": "Song", "artist": "Covers Band",
                "work_mbid": "work-1", "file_path": "/music/a.mp3",
            },
            {
                "id": "t2", "title": "Unresolved", "artist": "Covers Band",
                "file_path": "/music/b.mp3",
            },
            {
                "id": "t3", "title": "Stored (Old Cover)", "artist": "Covers Band",
                "is_cover": 1, "original_cover_artist": "Old Original",
                "file_path": "/music/c.mp3",
            },
        ]
        results = det.detect_covers_for_album("Album", "Covers Band", tracks)

        assert det.last_pass_counts["incomplete"] is True
        assert det.last_pass_counts["dropped_requests"] > 0
        assert det.last_pass_counts["retry_queued"] >= 1
        assert any(r["track_id"] == "t1" and r["is_cover"] for r in results)
        assert any(u["track_id"] == "t1" for u in applied), "confirmed hit must be recorded"
        assert cleared == [], "unconfirmed verdicts must not be cleared on an incomplete pass"
        assert file_writes == [], "file tags must not be written while incomplete"
        assert stamped == [], "cover_last_checked must not be stamped while incomplete"

        assert crq.backlog_count() >= 1
        assert crq.has_pending_for_album("Covers Band", "Album")
        from db.engine import db_session

        with db_session() as session:
            rows = session.execute(
                text("SELECT track_id, status, attempt_count FROM cover_retry_queue")
            ).fetchall()
        assert rows, "failed tracks must be persisted in cover_retry_queue"
        assert all(row[1] in ("pending", "retry") for row in rows)

    def test_open_breaker_skips_inline_lookups_and_enqueues_immediately(
        self, monkeypatch
    ):
        import api_clients.musicbrainz_http as mbhttp

        drops = {"n": 0}
        monkeypatch.setattr(mbhttp, "circuit_drop_count", lambda: drops["n"])
        monkeypatch.setattr(mbhttp, "circuit_remaining_seconds", lambda: 45.0)
        monkeypatch.setattr(mbhttp, "circuit_reset_at", lambda: time.time() + 45.0)

        mb = _OutageMB(drops, bump=False)
        det = impl.CoverDetector(db_connection=None)
        det.mb = mb
        det._load_cover_checked_map = lambda ids: {}
        # Force a dropped delta at the end: the breaker is already open.
        drops["n"] = 0
        orig = mb.browse_work_recordings
        det._clear_unconfirmed_verdicts = lambda *a, **k: None
        det._persist_checked = lambda *a, **k: None
        monkeypatch.setattr(impl, "apply_cover_metadata_batch", lambda *a, **k: [])

        # Make the pass observe a drop while the breaker is open.
        def _browse(*a, **k):
            drops["n"] += 1
            return []

        mb.browse_work_recordings = _browse
        det.detect_covers_for_album(
            "Album", "Covers Band",
            [{"id": "t1", "title": "A", "artist": "Covers Band", "work_mbid": "work-1"}],
        )
        assert det.last_pass_counts["incomplete"] is True
        assert det.last_pass_counts["dropped_requests"] > 0
        assert mb.browses == 0, "an open breaker must not be hammered inline"
        assert crq.backlog_count() >= 1

    def test_transient_dropped_response_is_retried_and_pass_completes(
        self, monkeypatch
    ):
        """One 5xx must not abort the whole album.

        The HTTP client increments the drop counter on a 5xx even before the
        breaker threshold is reached (MusicBrainz commonly overloads one request
        and answers the next). The cover pass retries the lookup inline while
        the breaker is closed, and a recovered pass must not be reported
        incomplete or suppress tag writes.
        """
        import api_clients.musicbrainz_http as mbhttp

        drops = {"n": 0}
        monkeypatch.setattr(mbhttp, "circuit_drop_count", lambda: drops["n"])
        monkeypatch.setattr(mbhttp, "circuit_remaining_seconds", lambda: 0.0)
        monkeypatch.setattr(mbhttp, "circuit_reset_at", lambda: 0.0)
        monkeypatch.setattr(impl, "_inline_retry_delay", lambda attempt: 0.0)

        class _FlakyWorkMB:
            def __init__(self):
                self.browse_calls = 0

            def browse_work_recordings(self, work_id, inc=None, limit=100, offset=0):
                self.browse_calls += 1
                if self.browse_calls == 1:
                    drops["n"] += 1
                    return []
                return [_recording("rec-orig", "The Original", "1980-01-01")]

            def get_work(self, work_id, inc=None):
                return {"id": work_id, "title": "Song", "relations": []}

            def get_recording(self, mbid, inc=None):
                return _recording(
                    "rec-orig", "The Original", "1980-01-01", title="Song"
                )

        mb = _FlakyWorkMB()
        det = impl.CoverDetector(db_connection=None)
        det.mb = mb
        det._load_cover_checked_map = lambda ids: {}
        det._clear_unconfirmed_verdicts = lambda *a, **k: None
        det._persist_checked = lambda *a, **k: None
        applied: list[dict] = []
        monkeypatch.setattr(
            impl,
            "apply_cover_metadata_batch",
            lambda conn, ups: applied.extend(ups)
            or [u["track_id"] for u in ups],
        )

        results = det.detect_covers_for_album(
            "Album", "Covers Band",
            [{"id": "t1", "title": "Song", "artist": "Covers Band",
              "work_mbid": "work-1", "file_path": "/music/a.mp3"}],
        )

        assert mb.browse_calls >= 2, "the dropped response was not retried"
        assert results and results[0]["original_artist"] == "The Original"
        assert det.last_pass_counts["incomplete"] is False
        assert det.last_pass_counts.get("dropped_requests", 0) == 0
        assert applied, "a recovered pass must apply the confirmed cover"
        assert crq.backlog_count() == 0

    def test_a_persistently_dropped_lookup_defers_the_rest_of_the_pass(
        self, monkeypatch
    ):
        """A 5xx becomes an EMPTY payload, not an exception.

        A persistent run of drops must retry a bounded number of times, then
        stop the rest of the pass and queue the durable retry instead of
        grinding through every track/technique while MusicBrainz is down.
        """
        import api_clients.musicbrainz_http as mbhttp

        drops = {"n": 0}
        monkeypatch.setattr(mbhttp, "circuit_drop_count", lambda: drops["n"])
        monkeypatch.setattr(mbhttp, "circuit_remaining_seconds", lambda: 0.0)
        monkeypatch.setattr(mbhttp, "circuit_reset_at", lambda: 0.0)
        monkeypatch.setattr(impl, "_inline_retry_delay", lambda attempt: 0.0)

        class _DroppingMB:
            def __init__(self):
                self.calls = 0

            def get_recording(self, mbid, inc=None):
                self.calls += 1
                drops["n"] += 1
                return {}

            def search_recordings(self, query, limit=10):
                self.calls += 1
                drops["n"] += 1
                return []

            def browse_work_recordings(self, *a, **k):
                self.calls += 1
                drops["n"] += 1
                return []

        mb = _DroppingMB()
        det = impl.CoverDetector(db_connection=None)
        det.mb = mb
        det._load_cover_checked_map = lambda ids: {}
        det._clear_unconfirmed_verdicts = lambda *a, **k: None
        det._persist_checked = lambda *a, **k: None
        tracks = [
            {
                "id": f"t{i}",
                "title": f"Song {i}",
                "artist": "Covers Band",
                "recording_mbid": f"rec-{i}",
                "musicbrainz_album_mbid": "rel-1",
            }
            for i in range(1, 14)
        ]

        det.detect_covers_for_album("Album", "Covers Band", tracks)

        assert mb.calls == 3, (
            "the lookup must be retried inline before the pass is deferred; "
            f"got {mb.calls} calls"
        )
        assert det.last_pass_counts["incomplete"] is True
        assert det.last_pass_counts["deferred"] is True
        assert crq.has_pending_for_album("Covers Band", "Album")


class TestRecoveryDrain:
    def test_clean_recovery_drains_queue_and_requests_one_rescan(self, monkeypatch):
        import api_clients.musicbrainz_http as mbhttp
        from services.enrichment import cover_detection_service as cds
        from services.scanning import navidrome_rescan_service as rescan_svc

        monkeypatch.setattr(mbhttp, "circuit_remaining_seconds", lambda: 0.0)
        monkeypatch.setattr(mbhttp, "circuit_reset_at", lambda: 0.0)

        crq.hold_rescan_for_cover_incomplete("test")
        crq.enqueue_cover_retry(
            track_id="t1", artist="Covers Band", album="Album",
            scope_key="Album|t1", title="Song", attempt_count=0,
        )
        monkeypatch.setattr(
            cds, "load_tracks_for_album",
            lambda artist, album: [{"id": "t1", "title": "Song", "artist": "Covers Band"}],
        )
        calls: list[tuple] = []

        class _CleanResults(list):
            pass_counts = {
                "cover_total": 1, "new_count": 1, "repaired_count": 0,
                "dropped_requests": 0, "incomplete": False,
            }

        def _fake_detect(album, artist, tracks, conn=None, force=False, recording_details=None):
            calls.append((album, artist, len(tracks), force))
            return _CleanResults([])

        monkeypatch.setattr(cds, "detect_covers_for_album", _fake_detect)
        rescans: list[str] = []
        monkeypatch.setattr(
            rescan_svc, "request_rescan", lambda reason="": rescans.append(reason) or True
        )

        stats = crq.drain_cover_retry_queue(limit=10)
        assert stats["completed"] >= 1
        assert stats["incomplete"] if "incomplete" in stats else True
        assert stats["retry"] == 0
        assert stats["backlog"] == 0
        assert crq.backlog_count() == 0
        assert calls and calls[0][0] == "Album"
        assert len(rescans) == 1, "a clean recovery requests exactly one rescan"

    def test_drain_respects_open_breaker_reset_time(self, monkeypatch):
        import api_clients.musicbrainz_http as mbhttp

        reset_epoch = time.time() + 90.0
        monkeypatch.setattr(mbhttp, "circuit_remaining_seconds", lambda: 90.0)
        monkeypatch.setattr(mbhttp, "circuit_reset_at", lambda: reset_epoch)
        crq.enqueue_cover_retry(
            track_id="t1", artist="Covers Band", album="Album",
            scope_key="Album|t1", title="Song",
        )
        stats = crq.drain_cover_retry_queue(limit=10)
        assert stats["deferred"] is True
        assert stats["processed"] == 0
        assert stats["breaker_reset_at"]
        from db.engine import db_session

        with db_session() as session:
            row = session.execute(
                text("SELECT status, next_retry_at FROM cover_retry_queue WHERE track_id='t1'")
            ).fetchone()
        assert row is not None and row[0] == "retry"
        if isinstance(row[1], datetime):
            assert row[1] >= datetime.fromtimestamp(reset_epoch) - timedelta(seconds=5)


class TestMemoizationAndInlineRetry:
    def test_repeated_work_chain_and_earliest_lookups_are_memoized(self):
        class _CountingMB:
            def __init__(self):
                self.calls = {"get_work": 0, "browse": 0}

            def get_work(self, work_id, inc=None):
                self.calls["get_work"] += 1
                if inc and "work-rels" in inc:
                    return {
                        "id": work_id, "title": "Derivative",
                        "relations": [{
                            "type": "based on", "target-type": "work",
                            "work": {"id": "base-1", "title": "Derivative"},
                        }],
                    }
                return {"id": work_id, "title": "Derivative", "relations": []}

            def browse_work_recordings(self, work_id, inc=None, limit=100, offset=0):
                self.calls["browse"] += 1
                return [_recording("rec-1", "Original")] if offset == 0 else []

            def get_recording(self, mbid, inc=None):
                return _recording("rec-1", "Original")

        det = impl.CoverDetector(db_connection=None)
        mb = _CountingMB()
        det.mb = mb
        assert det._work_base_ids("deriv-1") == [{"id": "base-1", "title": "Derivative"}]
        assert det._work_base_ids("deriv-1") == [{"id": "base-1", "title": "Derivative"}]
        assert mb.calls["get_work"] == 1, "work derivative chain must be memoized"
        first = det._earliest_across_pages({"base-1"}, performer="Band")
        second = det._earliest_across_pages({"base-1"}, performer="Band")
        assert first == second and first is not None
        assert mb.calls["browse"] == 1, "earliest-recording lookup must be memoized"

    def test_inline_retry_is_bounded_and_skipped_when_breaker_open(self, monkeypatch):
        delays: list[float] = []
        monkeypatch.setattr(impl, "_inline_retry_delay", lambda attempt: delays.append(attempt) or 0.0)
        det = impl.CoverDetector(db_connection=None)
        calls = {"n": 0}

        def _flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise TimeoutError("503 service unavailable")
            return "ok"

        monkeypatch.setattr(impl, "_mb_circuit_remaining", lambda: 0.0)
        assert det._mb_call(_flaky, label="flaky") == "ok"
        assert calls["n"] == 3
        assert len(delays) == 2

        monkeypatch.setattr(impl, "_mb_circuit_remaining", lambda: 30.0)
        calls["n"] = 0
        assert det._mb_call(_flaky, label="open") is None
        assert calls["n"] == 0


class TestLockDiscipline:
    def test_catalogue_lock_timeout_fails_fast(self, tmp_path, monkeypatch):
        import services.catalogue_mutation_lock as lock

        monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
        monkeypatch.setattr(lock, "_lock_path", lambda: str(tmp_path / "catalogue.lock"))
        monkeypatch.setattr(lock, "_try_exclusive_file_lock", lambda _h: False)

        started = time.monotonic()
        with lock.catalogue_mutation_lock("short", timeout=0.05) as acquired:
            assert acquired is False
        assert time.monotonic() - started < 0.8

    def test_file_lock_wait_sleeps_outside_priority_process_lock(self, tmp_path, monkeypatch):
        import services.catalogue_mutation_lock as lock

        monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
        monkeypatch.setattr(lock, "_lock_path", lambda: str(tmp_path / "catalogue.lock"))
        monkeypatch.setattr(lock, "_try_exclusive_file_lock", lambda _h: False)
        got = {}

        def _waiter():
            with lock.catalogue_mutation_lock("waiter", timeout=1.0) as acquired:
                got["waiter"] = acquired

        t = threading.Thread(target=_waiter)
        t.start()
        time.sleep(0.05)
        started = time.monotonic()
        with lock._priority_process_lock(timeout=0.3) as acquired:
            assert acquired is True, "a waiter must not hold the process lock while sleeping"
        assert time.monotonic() - started < 0.3
        t.join(2.0)
        assert got.get("waiter") is False

    def test_reentrant_lock_still_works(self, tmp_path, monkeypatch):
        import services.catalogue_mutation_lock as lock

        monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
        monkeypatch.setattr(lock, "_lock_path", lambda: str(tmp_path / "catalogue.lock"))
        with lock.catalogue_mutation_lock("outer") as outer:
            with lock.catalogue_mutation_lock("inner") as inner:
                assert outer is True and inner is True
