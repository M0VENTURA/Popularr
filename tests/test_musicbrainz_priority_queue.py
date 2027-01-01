"""MusicBrainz priority queue: WebUI > Download Queue > Background Scan.

All MusicBrainz HTTP requests claim a scheduled turn.  Higher tiers wait for
the current lower-tier in-flight request to finish, then run before lower tiers
resume; a WebUI request keeps a request-scoped lease so background work stays
paused for the whole page action.  The circuit breaker delays requests instead
of dropping them.
"""

from __future__ import annotations

import threading
import time

import pytest

import api_clients.musicbrainz_http as mb
import services.musicbrainz_priority as mp
from services.foreground_priority import (
    PRIORITY_BACKGROUND_SCAN,
    PRIORITY_DOWNLOAD_QUEUE,
    PRIORITY_WEBUI,
    begin_foreground_request_scope,
    current_foreground_request_token,
    current_priority,
    end_foreground_request_scope,
    foreground_mode,
    is_foreground,
    priority_mode,
)


@pytest.fixture()
def priority_state(tmp_path, monkeypatch):
    path = tmp_path / "musicbrainz_priority.json"
    monkeypatch.setenv(mp.STATE_FILE_ENV, str(path))
    mp.reset_priority_state()
    yield path
    mp.reset_priority_state()


def test_the_three_priority_tiers(priority_state):
    assert current_priority() == PRIORITY_BACKGROUND_SCAN
    with priority_mode(PRIORITY_DOWNLOAD_QUEUE):
        assert current_priority() == PRIORITY_DOWNLOAD_QUEUE
        with foreground_mode(True):
            assert current_priority() == PRIORITY_WEBUI
        assert current_priority() == PRIORITY_DOWNLOAD_QUEUE
    assert current_priority() == PRIORITY_BACKGROUND_SCAN


def test_a_higher_priority_turn_waits_for_the_active_lower_tier(priority_state):
    p3 = mp.acquire_turn(PRIORITY_BACKGROUND_SCAN)
    assert p3

    got: list[str] = []
    release_p1 = threading.Event()

    def _p1():
        token = mp.acquire_turn(PRIORITY_WEBUI)
        got.append("p1")
        release_p1.wait(5)
        mp.release_turn(token)

    thread = threading.Thread(target=_p1)
    thread.start()
    time.sleep(0.15)
    assert got == [], "WebUI turn overlapped the active background turn"

    # While the WebUI turn is waiting, a new background turn must not start.
    p3_second: list[str] = []

    def _p3():
        token = mp.acquire_turn(PRIORITY_BACKGROUND_SCAN)
        p3_second.append("p3")
        mp.release_turn(token)

    t3 = threading.Thread(target=_p3)
    t3.start()
    time.sleep(0.15)
    assert p3_second == [], "background work started while a WebUI turn was waiting"

    mp.release_turn(p3)
    thread.join(5)
    assert got == ["p1"], "WebUI turn did not run after the background request finished"
    assert p3_second == [], "background work resumed while WebUI held its turn"
    release_p1.set()
    thread.join(5)
    t3.join(5)
    assert p3_second == ["p3"]


def test_webui_request_scope_pauses_background_work_until_request_end(priority_state):
    scope_token = begin_foreground_request_scope()
    assert scope_token
    assert current_foreground_request_token() == scope_token
    assert mp.register_foreground_scope(scope_token)

    acquired: list[str] = []

    def _bg():
        token = mp.acquire_turn(PRIORITY_BACKGROUND_SCAN)
        if token:
            acquired.append("bg")
            mp.release_turn(token)

    thread = threading.Thread(target=_bg)
    thread.start()
    time.sleep(0.15)
    assert acquired == [], "background turn started during a WebUI request lease"

    end_foreground_request_scope(scope_token)
    thread.join(5)
    assert acquired == ["bg"]


async def test_a_webui_search_route_runs_at_webui_priority(client, monkeypatch):
    from routes import musicbrainz_routes as mr

    captured: dict[str, object] = {}

    def _fake_worker(payload):
        captured["foreground"] = is_foreground()
        captured["priority"] = current_priority()
        captured["token"] = current_foreground_request_token()
        return {"success": True, "releases": []}

    monkeypatch.setattr(mr, "_musicbrainz_search_worker", _fake_worker)

    resp = await client.post(
        "/api/musicbrainz/search",
        json={"artist": "Adele", "album": "Greatest Hits"},
    )

    assert resp.status_code == 200
    assert captured["foreground"] is True
    assert captured["priority"] == PRIORITY_WEBUI
    assert captured["token"], "the WebUI request lease token was not propagated"
    await resp.get_json()


def test_background_requests_are_delayed_by_the_breaker_not_dropped():
    """Covered in more detail in test_musicbrainz_thread_drop_count.py."""
    assert hasattr(mb, "_scheduled_turn")


class TestForegroundLeaseOnEveryPath:
    """A WebUI lookup must publish its foreground lease even when it is QUEUED.

    ``_priority_turn`` registers the lease for the direct path, but a queued
    WebUI lookup skips that turn (the queue dispatcher executes the row), so
    ``foreground_scope_active()`` stayed False: the background scan was not
    paused between the UI's sequential MusicBrainz calls and kept competing for
    the 1 req/s slot / re-opening the breaker underneath the lookup.
    """

    @staticmethod
    def _reset_mb(monkeypatch):
        monkeypatch.setattr(mb, "_strict_throttle", lambda: None)
        monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", 0.0)
        monkeypatch.setattr(mb, "_TRANSPORT_FAILURES", 0)
        monkeypatch.setattr(mb, "_HTTP_FAILURES", 0)
        monkeypatch.setattr(mb, "_FG_WAITING", 0)
        monkeypatch.setattr(mb, "_FG_ACTIVE", 0)
        monkeypatch.setattr(mb, "_BG_INFLIGHT", 0)
        mb._ETAG_CACHE.clear()
        mb._NOT_FOUND_CACHE.clear()

    def test_a_queued_webui_lookup_publishes_the_foreground_lease(
        self, priority_state, tmp_path, monkeypatch
    ):
        monkeypatch.setenv(mp.BREAKER_FILE_ENV, str(tmp_path / "musicbrainz_breaker.json"))
        self._reset_mb(monkeypatch)
        from services.enrichment import musicbrainz_request_dispatcher as dispatcher

        monkeypatch.setattr(dispatcher, "queue_available", lambda *a, **k: True)
        monkeypatch.setattr(
            dispatcher, "submit_and_wait", lambda *a, **k: {"release-groups": []}
        )

        client = mb.MusicBrainzHttpClient(http_session=object())
        scope = begin_foreground_request_scope()
        try:
            assert mp.foreground_scope_active() is False
            with foreground_mode(True):
                payload = client.get("release-group/", params={"query": 'artist:"X"'})
            assert payload == {"release-groups": []}
            assert mp.foreground_scope_active() is True, (
                "a queued WebUI lookup must publish the request lease so the "
                "background scan pauses for the whole browser request"
            )
        finally:
            end_foreground_request_scope(scope)
        assert mp.foreground_scope_active() is False

    def test_a_background_lookup_does_not_publish_a_lease(
        self, priority_state, tmp_path, monkeypatch
    ):
        monkeypatch.setenv(mp.BREAKER_FILE_ENV, str(tmp_path / "musicbrainz_breaker.json"))
        self._reset_mb(monkeypatch)
        from services.enrichment import musicbrainz_request_dispatcher as dispatcher

        monkeypatch.setattr(dispatcher, "queue_available", lambda *a, **k: True)
        monkeypatch.setattr(dispatcher, "submit_and_wait", lambda *a, **k: {})

        client = mb.MusicBrainzHttpClient(http_session=object())
        client.get("release-group/", params={"query": 'artist:"X"'})
        assert mp.foreground_scope_active() is False


class TestScanPausesForForegroundLookups:
    def test_background_waits_until_the_lease_is_released(self, priority_state):
        scope = begin_foreground_request_scope()
        assert mp.register_foreground_scope(scope)
        waited: list[float] = []

        def _bg():
            waited.append(
                mp.wait_while_foreground_active(max_wait_seconds=5.0, poll_seconds=0.05)
            )

        thread = threading.Thread(target=_bg)
        thread.start()
        time.sleep(0.2)
        assert waited == [], "background work must wait while a foreground lookup is active"
        end_foreground_request_scope(scope)
        thread.join(5)
        assert waited and waited[0] > 0.1

    def test_the_wait_is_bounded(self, priority_state):
        scope = begin_foreground_request_scope()
        assert mp.register_foreground_scope(scope)
        try:
            started = time.monotonic()
            waited = mp.wait_while_foreground_active(
                max_wait_seconds=0.2, poll_seconds=0.05
            )
            elapsed = time.monotonic() - started
        finally:
            end_foreground_request_scope(scope)
        assert waited > 0
        assert elapsed < 2.0

    def test_no_wait_when_no_lookup_is_active(self, priority_state):
        assert mp.wait_while_foreground_active(max_wait_seconds=1.0, poll_seconds=0.05) == 0.0

    def test_the_scan_loops_call_the_pause(self):
        import pathlib

        root = pathlib.Path(__file__).resolve().parent.parent
        for rel in (
            "services/popularity/scan_stage_runner.py",
            "services/scanning/pipelines/popularity_pipeline.py",
        ):
            source = (root / rel).read_text(encoding="utf-8")
            assert "wait_while_foreground_active" in source, (
                f"{rel} must pause at the album/artist boundary while a WebUI "
                "MusicBrainz lookup is active"
            )


def test_compare_does_not_fail_fast_on_a_background_opened_breaker(monkeypatch):
    from services.enrichment import musicbrainz_service as mbs

    class _EmptyClient:
        def get_release(self, *_a, **_k):
            return {}

    monkeypatch.setattr(mbs, "get_shared_mb_client", lambda: _EmptyClient())
    monkeypatch.setattr(
        mbs,
        "get_musicbrainz_best_release",
        lambda *_a, **_k: {"success": False, "best_release": None},
    )
    monkeypatch.setattr(mbs, "resolve_release_id", lambda *_a, **_k: "release-1")
    monkeypatch.setattr(mbs, "fetch_musicbrainz_release_metadata", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "api_clients.musicbrainz_http.circuit_remaining_seconds",
        lambda: 60.0,
    )

    with foreground_mode(True):
        result = mbs.compare_musicbrainz_release("Adele", "Greatest Hits", "rg-1")

    error = str(result.get("error") or "").lower()
    assert "temporarily unavailable" not in error
    assert "timed out; try again shortly" not in error


class TestLookupResultCount:
    def test_release_payload_counts_media_tracks_not_empty_genres(self):
        from api_clients.musicbrainz_http import _lookup_result_count

        release = {
            "id": "rel-1",
            "genres": [],
            "media": [
                {"tracks": [{"id": "t1"}, {"id": "t2"}]},
                {"tracks": [{"id": "t3"}]},
            ],
        }
        assert _lookup_result_count(release) == 3

    def test_empty_search_results_still_count_zero(self):
        from api_clients.musicbrainz_http import _lookup_result_count

        assert _lookup_result_count({"releases": []}) == 0
        assert _lookup_result_count({"release-groups": [{"id": "rg"}]}) == 1


class TestBackgroundReleaseDiscoveryPriority:
    def test_discovery_drops_to_the_lowest_tier_only_in_background(self):
        from services.foreground_priority import (
            PRIORITY_BACKGROUND_RELEASE_DISCOVERY,
            lowest_priority_if_background,
        )

        # Default / popularity-scan worker context: tier 3 drops to tier 4.
        assert current_priority() == PRIORITY_BACKGROUND_SCAN
        with lowest_priority_if_background():
            assert current_priority() == PRIORITY_BACKGROUND_RELEASE_DISCOVERY
        assert current_priority() == PRIORITY_BACKGROUND_SCAN

        # A user action and a download-queue worker keep their own tier.
        with foreground_mode(True):
            with lowest_priority_if_background():
                assert current_priority() == PRIORITY_WEBUI
        with priority_mode(PRIORITY_DOWNLOAD_QUEUE):
            with lowest_priority_if_background():
                assert current_priority() == PRIORITY_DOWNLOAD_QUEUE

    def test_upcoming_matching_search_uses_the_lowest_tier(self, monkeypatch):
        from services.foreground_priority import PRIORITY_BACKGROUND_RELEASE_DISCOVERY
        from services.upcoming_releases import matching_service as ms

        seen: list[int] = []

        class _Client:
            def search_release_groups(self, query, limit=10):
                seen.append(current_priority())
                return []

        monkeypatch.setattr(ms, "_get_mb_client", lambda: _Client())

        ms._search_release_groups("artist album", 5)
        assert seen == [PRIORITY_BACKGROUND_RELEASE_DISCOVERY]

        seen.clear()
        with foreground_mode(True):
            ms._search_release_groups("artist album", 5)
        assert seen == [PRIORITY_WEBUI]

    def test_upcoming_fetcher_search_uses_the_lowest_tier(self, monkeypatch):
        from datetime import date

        from services.foreground_priority import PRIORITY_BACKGROUND_RELEASE_DISCOVERY
        from services.upcoming_releases import musicbrainz_fetcher_service as mf

        seen: list[int] = []

        class _Client:
            def search_release_groups(self, query, limit=10):
                seen.append(current_priority())
                return []

        mf._fetch_artist_release_groups(
            _Client(), "Artist", 5, date(2020, 1, 1), date(2020, 12, 31),
        )
        assert seen == [PRIORITY_BACKGROUND_RELEASE_DISCOVERY]
