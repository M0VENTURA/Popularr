"""Regression tests for the 8-hour popularity-scan stall cascade + startup crash.

The "N (of N) futures unfinished" cascade and the letter-scan dict crash had
several root causes, all covered here:

1. **Startup crash**: ``POST /api/scan/from-artist`` passed the progress
   ``extra`` dict POSITIONALLY into ``write_progress_with_current_artist``'s
   ``current_artist`` parameter → psycopg2 "can't adapt type 'dict'" on the
   VARCHAR column → the scan thread never started (letter-initiated scans
   from the artist page).

2. **Rate-limit lock-while-sleep**: ``APIRateLimiter.throttle_*`` slept
   UNDER the provider lock, so 4 concurrent scan workers serialised on the
   same provider — the per-track work could never finish within the album
   budget, and every album after the first stall dropped ALL of its tracks.

3. **No per-track wall-clock timeout**: a stuck worker (rate-limited to
   death) held its semaphore slot for the full 600s album budget, starving
   the other tracks.

4. **Post-singles/cover resource-exhaustion guard**: once an album's track
   workers were badly starved, the follow-up serial enrichment + cover
   passes only deepened the stall — they now skip when >=50% of the album's
   track workers failed/stalled.
"""

from __future__ import annotations

import threading
import time

import pytest


# ---------------------------------------------------------------------------
# 1. scan_state: dict-in-current_artist must not crash the write
# ---------------------------------------------------------------------------

class TestWriteProgressCurrentArtistCoercion:
    def test_extra_current_artist_as_dict_is_coerced(self, db_session):
        """A dict passed via ``extra`` (the letter-scan caller bug) must be
        coerced to a display string, NOT crash with psycopg2
        'can't adapt type dict'."""
        from sqlalchemy import text
        from db.engine import db_session as _db_session
        from services.scanning.scan_state import write_progress_with_current_artist

        with _db_session() as session:
            session.execute(text(
                "CREATE TABLE IF NOT EXISTS scan_states ("
                "scan_type TEXT PRIMARY KEY, is_running BOOLEAN, status TEXT, "
                "stop_requested BOOLEAN, current_artist TEXT, "
                "last_scanned_artist TEXT, extra_data TEXT, updated_at TEXT)"
            ))

        # This is EXACTLY what the old route did — the dict landed in
        # ``current_artist`` (4th positional arg) and crashed.
        write_progress_with_current_artist(
            "popularity_scan_progress.json",
            "popularity_scan",
            True,
            {
                "status": "starting",
                "resume_from": "Abba",
                "current_artist": "Abba",
                "processed_artists": 0,
                "total_artists": 0,
                "percent_complete": 0,
            },
        )

        # The row was written (no crash) and current_artist is a STRING.
        from services.scanning.scan_state import read_progress_file
        state = read_progress_file("popularity_scan_progress.json")
        assert state.get("is_running") is True
        assert isinstance(state.get("current_artist"), str)
        assert "Abba" in state["current_artist"]

    def test_positional_string_current_artist_still_works(self, db_session):
        """A plain string ``current_artist`` (all other callers) is unchanged."""
        from sqlalchemy import text
        from db.engine import db_session as _db_session
        from services.scanning.scan_state import write_progress_with_current_artist

        with _db_session() as session:
            session.execute(text(
                "CREATE TABLE IF NOT EXISTS scan_states ("
                "scan_type TEXT PRIMARY KEY, is_running BOOLEAN, status TEXT, "
                "stop_requested BOOLEAN, current_artist TEXT, "
                "last_scanned_artist TEXT, extra_data TEXT, updated_at TEXT)"
            ))

        write_progress_with_current_artist(
            "popularity_scan_progress.json",
            "popularity_scan",
            True,
            current_artist="Amorphis",
            extra={"status": "running", "percent_complete": 50},
        )
        from services.scanning.scan_state import read_progress_file
        state = read_progress_file("popularity_scan_progress.json")
        assert state["current_artist"] == "Amorphis"
        assert state.get("percent_complete") == 50


class TestScanFromArtistRouteUsesExtraKwarg:
    async def test_route_no_longer_passes_dict_positionally(self, app, client, monkeypatch):
        """The letter/artist scan route must pass the progress dict via
        ``extra=`` so ``current_artist`` stays a plain string."""
        from routes.scan_routes import popularity as pop_route

        source = open(pop_route.__file__, encoding="utf-8").read()
        # The route must use the keyword form (current_artist=artist) and
        # put the dict in extra=.
        assert "current_artist=artist" in source
        assert "extra={" in source


# ---------------------------------------------------------------------------
# 2. Rate limiter: sleep OUTSIDE the lock
# ---------------------------------------------------------------------------

class TestRateLimiterSleepsOutsideLock:
    def test_throttle_musicbrainz_sleeps_outside_lock(self, monkeypatch):
        import services.infrastructure.api_rate_limiter as arl

        limiter = arl.APIRateLimiter(state_file="/dev/null")
        limiter.state["musicbrainz_last_request"] = 0.0

        # Force a 0.3s wait (the real MIN interval is 1.0; shrink it so the
        # test is fast) — the sleep must NOT hold ``_mb_lock``.
        monkeypatch.setattr(arl, "MUSICBRAINZ_MIN_INTERVAL", 0.3)

        result = {"done": False}

        def _run():
            limiter.throttle_musicbrainz()
            result["done"] = True

        t = threading.Thread(target=_run)
        t.start()
        time.sleep(0.1)

        # While the worker is sleeping, the lock must be acquirable —
        # otherwise 4 scan workers serialise on it (the "N of N futures
        # unfinished" cascade).
        acquired = limiter._mb_lock.acquire(timeout=0.5)
        if acquired:
            limiter._mb_lock.release()
        t.join(timeout=5)

        assert acquired is True
        assert result["done"] is True

    def test_throttle_lastfm_sleeps_outside_lock(self, monkeypatch):
        import services.infrastructure.api_rate_limiter as arl

        limiter = arl.APIRateLimiter(state_file="/dev/null")
        limiter.state["lastfm_last_request"] = 0.0
        monkeypatch.setattr(arl, "LASTFM_RATE_LIMIT_PER_SECOND", 0.3)

        result = {"done": False}

        def _run():
            limiter.throttle_lastfm()
            result["done"] = True

        t = threading.Thread(target=_run)
        t.start()
        time.sleep(0.1)
        acquired = limiter._lastfm_lock.acquire(timeout=0.5)
        if acquired:
            limiter._lastfm_lock.release()
        t.join(timeout=5)

        assert acquired is True
        assert result["done"] is True

    def test_throttle_listenbrainz_sleeps_outside_lock(self, monkeypatch):
        import services.infrastructure.api_rate_limiter as arl

        limiter = arl.APIRateLimiter(state_file="/dev/null")
        limiter.state["listenbrainz_last_request"] = 0.0
        monkeypatch.setattr(arl, "LISTENBRAINZ_MIN_INTERVAL", 0.3)

        result = {"done": False}

        def _run():
            limiter.throttle_listenbrainz()
            result["done"] = True

        t = threading.Thread(target=_run)
        t.start()
        time.sleep(0.1)
        acquired = limiter._listenbrainz_lock.acquire(timeout=0.5)
        if acquired:
            limiter._listenbrainz_lock.release()
        t.join(timeout=5)

        assert acquired is True
        assert result["done"] is True


# ---------------------------------------------------------------------------
# 3. Scan runner: per-track wall-clock timeout + resource-exhaustion guard
# ---------------------------------------------------------------------------

class TestScanRunnerStallGuards:
    """⚠️ RE-BASELINED: per-track timeouts were removed on purpose.

    Abandoning an individual track future left a daemon thread holding a DB
    pool connection and a rate-limiter slot, so a scan accumulated zombies and
    starved the pool. The guard is now the ALBUM phase budget: exceed it, skip
    the album, drain the abandoned worker, and let the next run retry the album.

    On top of that budget there is a CHEAP EARLY-OUT: when most of the album's
    track workers returned ``None`` (``_track_failure_ratio`` >= 0.5), the
    post-singles enrichment and the deep cover pass are skipped outright — they
    would only spend the budget reaching the same conclusion. The two tests
    below pin the budget bound and the early-out separately; neither replaces
    the other.
    """

    def test_track_phase_is_bounded_per_album(self):
        """The whole track phase runs inside ``_bounded_album_phase`` with the
        budget scaled by the album's track count."""
        import services.popularity.scan_stage_runner as srr

        source = open(srr.__file__, encoding="utf-8").read()
        assert "_bounded_album_phase(" in source
        assert "_execute_track_jobs_safely," in source
        assert "section=\"album_track_phase\"" in source
        assert "seconds=_scale_album_budget(_album_budget, len(_track_jobs))" in source
        # The deliberate removal is documented at the worker definition.
        assert "Removed timeouts to prevent zombie thread leaks" in source

    def test_post_singles_enrichment_is_bounded_and_skips_on_mass_failure(self):
        """Two independent guards, both required.

        1. The BUDGET: enrichment + cover work runs under ``_bounded_album_phase``
           with the album budget, so a slow-but-healthy album is abandoned
           rather than allowed to stall the scan.
        2. The RATIO EARLY-OUT: ``_track_failure_ratio`` >= 0.5 sets
           ``_skip_post_singles`` and both phases are skipped with a log line
           naming why. It exists because a mass failure (DB errors, a bad
           payload — not a provider outage, which the circuit breaker already
           fails fast) would otherwise burn the whole budget to learn nothing.
        """
        import services.popularity.scan_stage_runner as srr

        source = open(srr.__file__, encoding="utf-8").read()
        # --- guard 1: the bounded phase ---
        assert "_post_singles_enrichment_work" in source
        assert "section=\"post_singles_enrichment\"" in source
        assert "seconds=_album_budget" in source
        # --- guard 2: the cheap failure-ratio early-out ---
        assert "def _track_failure_ratio(" in source
        assert "_failure_ratio = _track_failure_ratio(_track_results_ordered)" in source
        skip_at = source.index("_skip_post_singles = (")
        skip_block = source[skip_at: skip_at + 200]
        assert "_track_job_count > 0" in skip_block
        assert "_failure_ratio >= 0.5" in skip_block, (
            "the early-out threshold must stay at half the album's workers"
        )
        # Both consumers honour the flag, and say so in the scan log.
        assert "not _skip_post_singles" in source, (
            "the enrichment pass must be gated on the skip flag"
        )
        assert "Skipping post-singles enrichment" in source
        assert "Skipping cover detection" in source

    def test_album_stall_heartbeat_present(self):
        """The scan heartbeat reports the live album/position so a stalled
        album is diagnosable in real time instead of hours of silence."""
        import services.popularity.scan_stage_runner as srr

        source = open(srr.__file__, encoding="utf-8").read()
        assert "ScanHeartbeat(" in source
        assert ".touch()" in source
        assert "set_activity(" in source


class TestTrackFailureRatio:
    """``_track_failure_ratio`` — the cheap early-out's arithmetic.

    ``process_track`` returns ``None`` when a worker crashed; anything else
    (including an empty dict) counts as a result. The non-list / empty cases
    return 0.0 on purpose: the phase produced no results at all, which is the
    caller's "abandoned" path, not a mass failure — skipping there would double
    the budget logic with a wrong reason.
    """

    @staticmethod
    def _ratio(results):
        from services.popularity.scan_stage_runner import _track_failure_ratio

        return _track_failure_ratio(results)

    def test_empty_and_non_list_report_no_failures(self):
        assert self._ratio([]) == 0.0
        assert self._ratio(None) == 0.0
        assert self._ratio({}) == 0.0
        assert self._ratio("not a list") == 0.0

    def test_half_none_is_a_half(self):
        assert self._ratio([None, {}, {}, None]) == 0.5

    def test_all_none_is_everything(self):
        assert self._ratio([None, None, None]) == 1.0

    def test_a_healthy_album_is_zero(self):
        assert self._ratio([{}, {"ok": True}, {"track_id": "t"}]) == 0.0


# ---------------------------------------------------------------------------
# 4. Scheduler: queue processor must not block the event loop
# ---------------------------------------------------------------------------

class TestQueueProcessorNonBlocking:
    def test_scheduler_spawns_daemon_thread(self):
        """The APScheduler download-queue tick must run ``process_cycle`` on
        a daemon thread so a long maintenance pass never blocks the web
        worker's event loop and starves the popularity scan."""
        import services.scheduler.scheduler_service as sched

        source = open(sched.__file__, encoding="utf-8").read()
        assert "_download_queue_processor_tick" in source
        assert 'daemon=True' in source
        # The cycle is spawned, not invoked inline.
        assert ".start()" in source


# ---------------------------------------------------------------------------
# 5. Bounded call reporting
#
# ⚠️ The former ``TestDiscogsArtistIdLockNotHeldAcrossIO`` was deleted. It
# asserted the shape of ``album_stage._fetch_discogs_artist_id`` and the module
# lock, both removed: the artist lookup now lives in ``DiscogsService``, where
# the lock guards only the in-memory cache and the HTTP call happens outside it
# (see ``services/enrichment/discogs_service.py``). The invariant is tested
# there; keeping a source-shape assertion against a deleted private function
# only failed for the wrong reason.
# ---------------------------------------------------------------------------

class TestBoundedCallReport:
    """``_bounded_call_report`` must report WHY a bounded unit failed or was
    abandoned so the dashboard can show an investigation banner."""

    def test_ok_completion(self):
        from services.popularity.scan_stage_runner import _bounded_call_report

        report = _bounded_call_report(lambda: None, seconds=10, label="x")
        # The report carries the budget it ran under; asserting a bare
        # ``{"ok": True}`` contradicted the production contract.
        assert report["ok"] is True
        assert report["abandoned"] is False
        assert report["budget_seconds"] == 10
        assert report["result"] is None

    def test_raised_exception_reports_reason(self):
        from services.popularity.scan_stage_runner import _bounded_call_report

        def _boom():
            raise RuntimeError("disk full")

        report = _bounded_call_report(_boom, seconds=10, label="x")
        assert report["ok"] is False
        assert not report.get("abandoned", False)
        assert "disk full" in report["reason"]

    def test_timeout_reports_abandoned(self):
        from services.popularity.scan_stage_runner import _bounded_call_report

        def _hang():
            time.sleep(5)

        report = _bounded_call_report(_hang, seconds=0.2, label="hang")
        assert report["ok"] is False
        assert report["abandoned"] is True
        assert "budget" in report["reason"].lower()
        assert report["budget_seconds"] == pytest.approx(0.2)
