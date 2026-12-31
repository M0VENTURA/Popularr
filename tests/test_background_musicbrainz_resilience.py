"""Regression coverage for the background MusicBrainz resilience improvements."""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

from db.engine import DatabaseUnavailable


# ---------------------------------------------------------------------------
# 1. Catalogue lock: Navidrome import worker threads can run cleanup under the
#    import's already-held lock instead of timing out.
# ---------------------------------------------------------------------------


def test_import_worker_thread_can_run_cleanup_under_process_lock(tmp_path, monkeypatch):
    import services.scanning.cleanup as cleanup
    import services.catalogue_mutation_lock as lock

    monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(lock, "_lock_path", lambda: str(tmp_path / "catalogue.lock"))
    monkeypatch.setattr(lock, "_meta_path", lambda: str(tmp_path / "catalogue.json"))
    monkeypatch.setattr(cleanup, "_ids_with_unconfirmed_local_edits", lambda ids: set())
    deleted: list[set[str]] = []
    monkeypatch.setattr(
        cleanup,
        "delete_tracks_by_id",
        lambda ids, context="": deleted.append(set(ids)) or len(ids),
    )

    held = threading.Event()
    release = threading.Event()

    def _hold_import_lock():
        with lock.catalogue_mutation_lock("navidrome_import"):
            held.set()
            release.wait(5.0)

    owner = threading.Thread(target=_hold_import_lock)
    owner.start()
    assert held.wait(2.0)

    finished = threading.Event()

    def _worker():
        cleanup.cleanup_stale_artist_tracks_if_needed(
            artist_name="Artist",
            existing_track_ids={"gone"},
            navidrome_track_ids={"live"},
            allow_cleanup=True,
        )
        finished.set()

    worker = threading.Thread(target=_worker)
    worker.start()
    try:
        assert finished.wait(2.0), (
            "cleanup waited on the catalogue lock held by its own import process"
        )
    finally:
        release.set()
        owner.join(2.0)
        worker.join(2.0)

    assert deleted == [{"gone"}]
    assert lock.process_holds_catalogue_lock() is False


# ---------------------------------------------------------------------------
# 2. Shared circuit breaker across processes
# ---------------------------------------------------------------------------


def _reset_breaker(monkeypatch, tmp_path):
    import api_clients.musicbrainz_http as mb
    import services.musicbrainz_priority as mp

    path = tmp_path / "musicbrainz_breaker.json"
    monkeypatch.setenv(mp.BREAKER_FILE_ENV, str(path))
    monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", 0.0)
    monkeypatch.setattr(mb, "_CIRCUIT_LEVEL", 0)
    monkeypatch.setattr(mb, "_HTTP_FAILURES", 0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_EPOCH", 0.0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_AT", 0.0)
    return mb, mp, path


def test_another_process_breaker_deadline_is_honoured(monkeypatch, tmp_path):
    mb, mp, path = _reset_breaker(monkeypatch, tmp_path)
    path.write_text(
        json.dumps({"open_until": time.time() + 60, "pid": os.getpid() + 1}),
        encoding="utf-8",
    )

    assert mb._breaker_open() is True
    assert mb.circuit_remaining_seconds() > 50
    assert mb.MusicBrainzHttpClient().is_available() is False


def test_foreground_probe_closes_another_processes_shared_breaker(
    monkeypatch, tmp_path
):
    import contextlib

    import httpx

    from services.foreground_priority import foreground_mode

    mb, mp, path = _reset_breaker(monkeypatch, tmp_path)
    mp.publish_breaker_open_until(time.time() + 60)
    # Simulate a deadline owned by a different process.
    path.write_text(
        json.dumps({"open_until": time.time() + 60, "pid": os.getpid() + 1}),
        encoding="utf-8",
    )
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_AT", 0.0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_EPOCH", 0.0)
    monkeypatch.setattr(mb, "_strict_throttle", lambda: None)

    @contextlib.contextmanager
    def _noop_scheduled_turn(*_args, **_kwargs):
        yield

    monkeypatch.setattr(mb, "_scheduled_turn", _noop_scheduled_turn)

    class _Response:
        status_code = 200
        headers = {"etag": '"probe-etag"'}

        def __init__(self, url):
            self.url = httpx.URL(url)

        def raise_for_status(self):
            return None

        def json(self):
            return {"release-groups": []}

    class _Session:
        def __init__(self):
            self.calls = 0

        def get(self, url, **_kwargs):
            self.calls += 1
            return _Response(url)

    session = _Session()
    client = mb.MusicBrainzHttpClient(http_session=session)
    client.clear_caches()
    assert client.is_available() is False

    with foreground_mode(True):
        payload = client.get(
            "release-group/",
            params={"query": 'artist:"Ether Realm"', "fmt": "json"},
        )

    assert payload == {"release-groups": []}
    assert session.calls == 1, "foreground search must probe through the shared breaker"
    assert client.is_available() is True, (
        "a successful foreground probe must close the shared breaker immediately"
    )
    until_after, owner_after = mp.read_breaker_open_until()
    assert until_after == 0.0, "the other process's shared deadline was not cleared"
    assert owner_after == 0

    # A cached search payload must not suppress the foreground probe while the
    # breaker has been reopened by another process.
    path.write_text(
        json.dumps({"open_until": time.time() + 60, "pid": os.getpid() + 1}),
        encoding="utf-8",
    )
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_AT", 0.0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_EPOCH", 0.0)
    with foreground_mode(True):
        client.get(
            "release-group/",
            params={"query": 'artist:"Ether Realm"', "fmt": "json"},
        )
    assert session.calls == 2, "foreground search was served stale cache-only content"
    assert client.is_available() is True


def test_foreground_503_does_not_escalate_an_already_open_shared_breaker(
    monkeypatch, tmp_path
):
    import contextlib

    import httpx

    from services.foreground_priority import foreground_mode

    mb, mp, path = _reset_breaker(monkeypatch, tmp_path)
    until = time.time() + 60
    path.write_text(
        json.dumps({"open_until": until, "pid": os.getpid() + 1}),
        encoding="utf-8",
    )
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_AT", 0.0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_EPOCH", 0.0)
    monkeypatch.setattr(mb, "_strict_throttle", lambda: None)
    monkeypatch.setattr(mb, "_CIRCUIT_LEVEL", 0)
    monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", 0.0)

    @contextlib.contextmanager
    def _noop_scheduled_turn(*_args, **_kwargs):
        yield

    monkeypatch.setattr(mb, "_scheduled_turn", _noop_scheduled_turn)

    class _Session:
        def get(self, url, **_kwargs):
            request = httpx.Request("GET", url)
            response = httpx.Response(503, request=request)
            response.raise_for_status()
            return response

    client = mb.MusicBrainzHttpClient(http_session=_Session())
    with foreground_mode(True):
        result = client.get(
            "release-group/", params={"query": "artist:\"Adele\"", "fmt": "json"}
        )

    assert result == {}
    until_after, owner_after = mp.read_breaker_open_until()
    assert owner_after == os.getpid() + 1
    assert until_after <= until + 1.0, (
        "a foreground probe failure extended an already-open breaker window"
    )
    assert mb._CIRCUIT_LEVEL == 0


def test_retry_after_header_bounds_breaker_cooldown(monkeypatch, tmp_path):
    import contextlib

    import httpx

    mb, mp, path = _reset_breaker(monkeypatch, tmp_path)
    path.write_text(
        json.dumps({"open_until": 0, "pid": 0}), encoding="utf-8"
    )
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_AT", 0.0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_EPOCH", 0.0)
    monkeypatch.setattr(mb, "_strict_throttle", lambda: None)

    @contextlib.contextmanager
    def _noop_scheduled_turn(*_args, **_kwargs):
        yield

    monkeypatch.setattr(mb, "_scheduled_turn", _noop_scheduled_turn)

    class _Session:
        def get(self, url, **_kwargs):
            request = httpx.Request("GET", url)
            return httpx.Response(
                503, headers={"Retry-After": "12"}, request=request
            )

    client = mb.MusicBrainzHttpClient(http_session=_Session())
    for _ in range(int(mb._HTTP_FAILURE_THRESHOLD)):
        client.get("release-group/", params={"query": "artist:\"Adele\"", "fmt": "json"})
    remaining = mb.circuit_remaining_seconds()
    assert 10.0 <= remaining <= 13.0, (
        f"server Retry-After did not bound cooldown: {remaining}"
    )
    # A server-provided delay does not advance the local escalation ladder.
    assert mb._CIRCUIT_LEVEL == 0


def test_short_retry_after_does_not_shrink_the_breaker_ladder(monkeypatch, tmp_path):
    import contextlib

    import httpx

    mb, mp, path = _reset_breaker(monkeypatch, tmp_path)
    path.write_text(json.dumps({"open_until": 0, "pid": 0}), encoding="utf-8")
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_AT", 0.0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_EPOCH", 0.0)
    monkeypatch.setattr(mb, "_strict_throttle", lambda: None)

    @contextlib.contextmanager
    def _noop_scheduled_turn(*_args, **_kwargs):
        yield

    monkeypatch.setattr(mb, "_scheduled_turn", _noop_scheduled_turn)

    class _Session:
        def get(self, url, **_kwargs):
            request = httpx.Request("GET", url)
            return httpx.Response(
                503, headers={"Retry-After": "1"}, request=request
            )

    client = mb.MusicBrainzHttpClient(http_session=_Session())
    threshold = max(1, int(mb._HTTP_FAILURE_THRESHOLD))
    for _ in range(threshold):
        client.get("release-group/", params={"query": "artist:\"Adele\"", "fmt": "json"})
    assert mb._CIRCUIT_LEVEL == 1
    first = mb.circuit_remaining_seconds()
    assert first >= 9.0, (
        f"a 1-second Retry-After collapsed the breaker window to {first}s"
    )

    # The cooldown expires; the next consecutive run must continue up the ladder.
    monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", time.monotonic() - 1.0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_AT", 0.0)
    for _ in range(threshold):
        client.get("release-group/", params={"query": "artist:\"Adele\"", "fmt": "json"})
    assert mb._CIRCUIT_LEVEL == 2
    second = mb.circuit_remaining_seconds()
    assert second >= 29.0, (
        f"repeated 503s with a short Retry-After did not escalate: {second}s"
    )


def test_a_success_resets_the_consecutive_5xx_counter(monkeypatch, tmp_path):
    import contextlib

    import httpx

    mb, mp, path = _reset_breaker(monkeypatch, tmp_path)
    path.write_text(json.dumps({"open_until": 0, "pid": 0}), encoding="utf-8")
    monkeypatch.setattr(mb, "_strict_throttle", lambda: None)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_AT", 0.0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_EPOCH", 0.0)

    @contextlib.contextmanager
    def _noop_scheduled_turn(*_args, **_kwargs):
        yield

    monkeypatch.setattr(mb, "_scheduled_turn", _noop_scheduled_turn)
    responses = iter([
        httpx.Response(503), httpx.Response(503),
        httpx.Response(200, json={"artists": []}),
        httpx.Response(503), httpx.Response(503),
    ])

    class _Session:
        def get(self, url, **_kwargs):
            response = next(responses)
            response.request = httpx.Request("GET", url)
            return response

    client = mb.MusicBrainzHttpClient(http_session=_Session())
    params = {"query": 'artist:"Adele"', "fmt": "json"}
    client.get("artist/", params=params)
    client.get("artist/", params=params)
    assert mb._HTTP_FAILURES == 2

    client.get("artist/", params=params)
    assert mb._HTTP_FAILURES == 0, "a successful response must reset the 5xx streak"

    client.get("artist/", params=params)
    client.get("artist/", params=params)
    assert mb._CIRCUIT_OPEN_UNTIL == 0.0, "a broken streak must not trip the breaker"


def test_rolling_5xx_window_opens_breaker_despite_interleaved_successes(
    monkeypatch, tmp_path
):
    import contextlib

    import httpx

    mb, mp, path = _reset_breaker(monkeypatch, tmp_path)
    path.write_text(json.dumps({"open_until": 0, "pid": 0}), encoding="utf-8")
    monkeypatch.setattr(mb, "_strict_throttle", lambda: None)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_AT", 0.0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_EPOCH", 0.0)

    @contextlib.contextmanager
    def _noop_scheduled_turn(*_args, **_kwargs):
        yield

    monkeypatch.setattr(mb, "_scheduled_turn", _noop_scheduled_turn)
    threshold = int(mb._HTTP_FAILURE_WINDOW_THRESHOLD)
    responses = [
        httpx.Response(503),
        httpx.Response(503),
        httpx.Response(200, json={"artists": []}),
        httpx.Response(503),
        httpx.Response(503),
        httpx.Response(200, json={"artists": []}),
        httpx.Response(503),
    ]
    assert sum(1 for r in responses if r.status_code == 503) == threshold
    iterator = iter(responses)

    class _Session:
        def get(self, url, **_kwargs):
            response = next(iterator)
            response.request = httpx.Request("GET", url)
            return response

    client = mb.MusicBrainzHttpClient(http_session=_Session())
    params = {"query": 'artist:"Adele"', "fmt": "json"}
    for _ in range(len(responses) - 1):
        client.get("artist/", params=params)
    assert mb._CIRCUIT_OPEN_UNTIL == 0.0, (
        "four 5xx responses in the window must not trip it yet"
    )

    client.get("artist/", params=params)
    assert mb._CIRCUIT_OPEN_UNTIL > 0.0, (
        "the fifth 5xx response inside the rolling window must open the "
        "breaker even with interleaved successful requests"
    )


def test_rolling_5xx_window_is_not_cleared_by_404s(monkeypatch, tmp_path):
    import contextlib

    import httpx

    mb, mp, path = _reset_breaker(monkeypatch, tmp_path)
    path.write_text(json.dumps({"open_until": 0, "pid": 0}), encoding="utf-8")
    monkeypatch.setattr(mb, "_strict_throttle", lambda: None)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_AT", 0.0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_EPOCH", 0.0)

    @contextlib.contextmanager
    def _noop_scheduled_turn(*_args, **_kwargs):
        yield

    monkeypatch.setattr(mb, "_scheduled_turn", _noop_scheduled_turn)
    threshold = int(mb._HTTP_FAILURE_WINDOW_THRESHOLD)
    responses = [
        httpx.Response(503),
        httpx.Response(404),
        httpx.Response(503),
        httpx.Response(503),
        httpx.Response(200, json={"artists": []}),
        httpx.Response(503),
        httpx.Response(503),
    ]
    assert sum(1 for r in responses if r.status_code == 503) == threshold
    iterator = iter(responses)

    class _Session:
        def get(self, url, **_kwargs):
            response = next(iterator)
            response.request = httpx.Request("GET", url)
            return response

    client = mb.MusicBrainzHttpClient(http_session=_Session())
    for index in range(len(responses)):
        client.get(
            "artist/",
            params={"query": f'artist:"Adele {index}"', "fmt": "json"},
        )

    assert mb._CIRCUIT_OPEN_UNTIL > 0.0, (
        "a 404 between 5xx responses must not erase the rolling overload window"
    )


def test_foreground_transport_failure_does_not_escalate_breaker(monkeypatch, tmp_path):
    import httpx

    mb, mp, path = _reset_breaker(monkeypatch, tmp_path)
    path.write_text(
        json.dumps({"open_until": time.time() + 60, "pid": os.getpid() + 1}),
        encoding="utf-8",
    )
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_AT", 0.0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_EPOCH", 0.0)
    monkeypatch.setattr(mb, "_CIRCUIT_LEVEL", 0)
    monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", 0.0)
    monkeypatch.setattr(mb, "_TRANSPORT_FAILURES", 0)
    monkeypatch.setattr(mb, "_TRANSPORT_FAILURE_THRESHOLD", 1)

    exc = httpx.ConnectError("no route")
    opened = mb._record_transport_failure("release-group/", exc, foreground=True)
    assert opened is True
    # Foreground opens at the base 60s cooldown and leaves the ladder at 0.
    assert mb._CIRCUIT_LEVEL == 0
    remaining = mb.circuit_remaining_seconds()
    assert remaining <= 61.0, "foreground failure opened an escalated long hold"


def test_opening_and_closing_publishes_shared_deadline(monkeypatch, tmp_path):
    mb, mp, _path = _reset_breaker(monkeypatch, tmp_path)

    mb._publish_local_breaker_open(time.monotonic() + 30)
    until, owner = mp.read_breaker_open_until()
    assert owner == os.getpid()
    assert until > time.time() + 25

    monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", time.monotonic() + 30)
    mb._close_breaker()
    until_after, _owner_after = mp.read_breaker_open_until()
    assert until_after == 0.0


# ---------------------------------------------------------------------------
# 3. Durable MusicBrainz retry queue
# ---------------------------------------------------------------------------


def test_musicbrainz_retry_queue_persists_and_drains(monkeypatch):
    from services.enrichment import musicbrainz_retry_queue as q

    monkeypatch.setattr(q, "_breaker_remaining", lambda: 0.0)
    seen: list[dict] = []
    job_type = "test_success_job"
    q.register_musicbrainz_retry_job(job_type, lambda payload: seen.append(payload))

    q.enqueue_musicbrainz_retry(job_type, {"artist": "Adele", "album": "21"}, retry_key="ok-1")
    assert q.backlog_count() == 1

    stats = q.drain_musicbrainz_retry_queue(limit=10)

    assert stats["completed"] == 1
    assert seen == [{"artist": "Adele", "album": "21"}]
    assert q.backlog_count() == 0


def test_musicbrainz_retry_queue_reschedules_failures_with_backoff(monkeypatch):
    from services.enrichment import musicbrainz_retry_queue as q

    monkeypatch.setattr(q, "_breaker_remaining", lambda: 0.0)
    monkeypatch.setattr(q, "_breaker_reset_epoch", lambda: 0.0)
    job_type = "test_failure_job"

    def _boom(_payload):
        raise RuntimeError("provider still unavailable")

    q.register_musicbrainz_retry_job(job_type, _boom)
    q.enqueue_musicbrainz_retry(job_type, {"x": 1}, retry_key="fail-1")

    stats = q.drain_musicbrainz_retry_queue(limit=10)

    assert stats["retry"] == 1
    rows = q.list_pending_retries()
    assert len(rows) == 1
    assert rows[0]["retry_key"] == "fail-1"
    assert rows[0]["status"] == "retry"
    assert rows[0]["attempt_count"] == 1


def test_musicbrainz_retry_queue_defers_while_breaker_is_open(monkeypatch):
    from services.enrichment import musicbrainz_retry_queue as q

    monkeypatch.setattr(q, "_breaker_remaining", lambda: 60.0)
    q.enqueue_musicbrainz_retry("any_job", {"x": 1}, retry_key="deferred-1")

    stats = q.drain_musicbrainz_retry_queue(limit=10)

    assert stats["deferred"] is True
    assert stats["processed"] == 0
    assert q.backlog_count() == 1


def test_missing_track_refresh_outage_enqueues_durable_retry(monkeypatch):
    import services.metadata.album_missing_service as ams
    import api_clients.musicbrainz_http as mb
    from services.enrichment import musicbrainz_retry_queue as q

    monkeypatch.setattr(
        ams, "fetch_musicbrainz_release_metadata", lambda *_a, **_k: None
    )
    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: 30.0)
    monkeypatch.setattr(mb, "circuit_drop_count", lambda: 1)

    result = ams.get_missing_tracks("Adele", "Greatest Hits", release_mbid="rel-1")

    assert result.get("provider_error")
    rows = q.list_pending_retries()
    assert len(rows) == 1
    assert rows[0]["job_type"] == "album_missing_tracks"
    assert rows[0]["payload"]["release_mbid"] == "rel-1"


# ---------------------------------------------------------------------------
# 4. Confirmed misses vs provider-outage misses
# ---------------------------------------------------------------------------


FRESH = datetime.now(timezone.utc)
STALE = datetime.now(timezone.utc) - timedelta(days=60)


def _complete_track(**overrides):
    track = {
        "id": "t1",
        "title": "Track",
        "genres": "Rock",
        "lastfm_tags": "Rock",
        "musicbrainz_genres": None,
        "discogs_genres": None,
        "listenbrainz_genres": None,
        "spotify_genres": None,
        "essentia_genres": None,
        "manual_genres": None,
        "navidrome_genres": None,
        "final_score": 55.0,
        "musicbrainz_albumtype": "album",
        "recording_mbid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "lastfm_last_updated": "2026-01-01T00:00:00",
        "listenbrainz_last_updated": None,
    }
    track.update(overrides)
    return track


def test_confirmed_album_type_miss_stops_forcing_rerun():
    from services.popularity.scan_stage_runner import is_album_incomplete

    complete, _reason = is_album_incomplete([
        _complete_track(
            musicbrainz_albumtype="",
            musicbrainz_albumtype_checked_at=FRESH,
        )
    ])
    stale, reason = is_album_incomplete([
        _complete_track(
            musicbrainz_albumtype="",
            musicbrainz_albumtype_checked_at=STALE,
        )
    ])

    assert complete is False
    assert stale is True and "musicbrainz_albumtype" in reason


def test_album_type_needs_verification_when_lookup_never_completed():
    from services.popularity.scan_stage_runner import is_album_incomplete

    unverified, reason = is_album_incomplete([
        _complete_track(
            musicbrainz_albumtype="album",
            musicbrainz_albumtype_checked_at=None,
        )
    ])
    verified, _ = is_album_incomplete([
        _complete_track(
            musicbrainz_albumtype="album",
            musicbrainz_albumtype_checked_at=FRESH,
        )
    ])
    skipped, _ = is_album_incomplete([
        _complete_track(
            musicbrainz_albumtype="album",
            musicbrainz_albumtype_checked_at=None,
            album_lookup_skip="1",
        )
    ])

    assert unverified is True and "not verified" in reason
    assert verified is False
    assert skipped is False


def test_confirmed_release_group_and_discogs_misses_stop_reruns():
    from services.popularity.scan_stage_runner import is_album_incomplete

    rg_complete, _ = is_album_incomplete([
        _complete_track(
            musicbrainz_album_mbid="rel-1",
            musicbrainz_releasegroupid="",
            release_group_checked_at=FRESH,
        )
    ])
    discogs_complete, _ = is_album_incomplete([
        _complete_track(
            discogs_genres="Rock",
            discogs_album_id="",
            discogs_album_id_checked_at=FRESH,
        )
    ])
    discogs_stale, reason = is_album_incomplete([
        _complete_track(
            discogs_genres="Rock",
            discogs_album_id="",
            discogs_album_id_checked_at=STALE,
        )
    ])

    assert rg_complete is False
    assert discogs_complete is False
    assert discogs_stale is True and "Discogs album id" in reason


def test_missing_metadata_is_forced_even_in_popularity_mode():
    from services.popularity.scan_stage_runner import is_album_incomplete

    track = _complete_track(
        musicbrainz_albumtype="",
        recording_mbid="",
        musicbrainz_releasegroupid="",
        musicbrainz_album_mbid="",
        release_group_checked_at=None,
    )
    incomplete, reason = is_album_incomplete([track])
    assert incomplete is True
    assert reason


def test_album_type_stamp_only_written_when_lookup_completed(monkeypatch):
    from services.popularity.stages import album_stage

    monkeypatch.setattr(
        "services.metadata.album_lookup_skip_service.album_lookup_skip",
        lambda *_a, **_k: False,
    )
    monkeypatch.setattr(
        album_stage,
        "_lookup_musicbrainz_album_type",
        lambda *_a, **_k: (None, None),
    )
    import api_clients.musicbrainz_http as mb

    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: 0.0)
    monkeypatch.setattr(mb, "circuit_drop_count", lambda: 0)
    tracks = [{"title": "Track"}]
    album_stage._resolve_album_type("Artist", "Album", None, None, tracks)
    assert "musicbrainz_albumtype_checked_at" in tracks[0]
    assert "release_group_checked_at" in tracks[0]

    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: 30.0)
    tracks = [{"title": "Track"}]
    album_stage._resolve_album_type("Artist", "Album", None, None, tracks)
    assert "musicbrainz_albumtype_checked_at" not in tracks[0]


def test_a_resolved_album_type_still_stamps_while_the_circuit_is_busy(monkeypatch):
    """A lookup that returned a type IS complete, even if the circuit is open."""
    from services.popularity.stages import album_stage

    monkeypatch.setattr(
        "services.metadata.album_lookup_skip_service.album_lookup_skip",
        lambda *_a, **_k: False,
    )
    monkeypatch.setattr(
        album_stage,
        "_lookup_musicbrainz_album_type",
        lambda *_a, **_k: ("album", "rg-1"),
    )
    import api_clients.musicbrainz_http as mb

    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: 30.0)
    monkeypatch.setattr(mb, "circuit_drop_count", lambda: 0)
    tracks = [{"title": "Track"}]
    album_stage._resolve_album_type("Artist", "Album", None, None, tracks)
    assert "musicbrainz_albumtype_checked_at" in tracks[0]


def test_confirmed_empty_release_lookup_also_stamps_track_identity():
    from services.popularity.stages import track_stage

    payload = track_stage._resolve_track_mb_metadata(
        track_id="t1",
        track={
            "id": "t1",
            "title": "Track",
            "artist": "Artist",
            "recording_mbid": "rec-1",
            "genres": "Rock",
        },
        track_title="Track",
        track_artist="Artist",
        frozen_track=True,
        force_meta=False,
        options={"mb_batch_metadata": {}, "album_release_checked_empty": True},
    )
    assert "release_identity_checked_at" in payload["payload"]


# ---------------------------------------------------------------------------
# 5. Full-scan resume advances to the live checkpoint after an outage
# ---------------------------------------------------------------------------


def test_retry_uses_live_checkpoint_over_initial_resume_from(monkeypatch):
    from services.popularity import pipeline as pp

    calls: list[dict] = []

    def _scan(**kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise DatabaseUnavailable(1.0)
        return {"tracks_processed": 1}

    scanner = types.SimpleNamespace(__name__="fake_scanner", run_scan=_scan)
    monkeypatch.setattr(pp, "_load_scanner_module", lambda: scanner)
    monkeypatch.setattr(pp, "_reload_config_before_scan", lambda: None)
    monkeypatch.setattr(pp, "_log_scan_config", lambda: None)
    monkeypatch.setattr(pp, "clear_stop_request", lambda *a, **k: None)
    monkeypatch.setattr(pp, "_resume_artist_from_checkpoint", lambda _p: "Korn")
    monkeypatch.setattr("db.engine.is_db_outage_active", lambda: True)
    monkeypatch.setattr("db.engine.wait_for_db_available", lambda **kwargs: True)
    monkeypatch.setattr(
        "services.scanning.scan_concurrency.scan_slot",
        lambda *a, **k: contextlib.nullcontext(),
    )
    monkeypatch.setattr(pp, "refresh_curated_playlists", lambda **k: None, raising=False)
    monkeypatch.setattr(pp, "write_progress_with_current_artist", lambda *a, **k: None)

    result = pp.run_popularity_scan(
        progress_file="popularity_scan", resume_from="Drowning Pool"
    )

    assert result == {"tracks_processed": 1}
    assert len(calls) == 2
    assert calls[0].get("resume_from") == "Drowning Pool"
    assert calls[1].get("resume_from") == "Korn"


# ---------------------------------------------------------------------------
# 6. Preservation rate: incomplete popularity evidence is not frozen
# ---------------------------------------------------------------------------


def test_freeze_requires_complete_popularity_sources():
    from services.popularity.popularity_cache_policy import should_freeze_track

    complete = {
        "year": "2000",
        "final_score": 55.0,
        "lastfm_listeners": 100,
        "lastfm_last_updated": "2026-01-01T00:00:00",
        "listenbrainz_listens": 0,
        "listenbrainz_last_updated": "2026-01-01T00:00:00",
    }
    never_asked = dict(complete)
    never_asked["listenbrainz_last_updated"] = None

    assert should_freeze_track(complete) is True
    assert should_freeze_track(never_asked) is False


# ---------------------------------------------------------------------------
# 7. Scan completion: missing IDs are looked up and stored genres cleaned
# ---------------------------------------------------------------------------


class _FakeMappings:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeResult:
    def __init__(self, rows=None):
        self._rows = rows or []
        self.rowcount = 1

    def mappings(self):
        return _FakeMappings(self._rows)

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeSession:
    def __init__(self, select_rows):
        self.select_rows = select_rows
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params=None):
        sql = str(statement).strip()
        if isinstance(params, list):
            self.calls.extend((sql, item) for item in params)
        else:
            self.calls.append((sql, params))
        if sql.upper().startswith("SELECT"):
            return _FakeResult(self.select_rows)
        return _FakeResult()

    def commit(self):
        pass


def test_album_artist_mbid_lookup_fills_missing_rows_and_stamps(monkeypatch):
    from services.popularity.stages import album_stage

    rows = [
        {
            "id": "t1",
            "artist": "The Offspring",
            "album_artist": "The Offspring",
            "musicbrainz_artistid": "",
            "musicbrainz_albumartistid": "",
        },
        {
            "id": "t2",
            "artist": "Guest",
            "album_artist": "The Offspring",
            "musicbrainz_artistid": "",
            "musicbrainz_albumartistid": "existing-album-artist-id",
        },
    ]
    session = _FakeSession(rows)
    monkeypatch.setattr(album_stage, "db_session", lambda: session)
    monkeypatch.setattr(
        album_stage, "_persist_artist_external_ids", lambda *a, **k: None
    )
    import api_clients.musicbrainz_http as mbhttp

    monkeypatch.setattr(mbhttp, "circuit_drop_count", lambda: 0)
    monkeypatch.setattr(mbhttp, "circuit_remaining_seconds", lambda: 0.0)

    tracks = [dict(rows[0]), dict(rows[1])]
    album_stage._fetch_musicbrainz_artist_id("The Offspring", tracks)

    updates = [(sql, params) for sql, params in session.calls if not sql.upper().startswith("SELECT")]
    assert any(
        "musicbrainz_albumartistid = :mbid" in sql
        and params.get("mbid") == "existing-album-artist-id"
        for sql, params in updates
    )
    assert any(
        "album_artist_mbid_checked_at = :now" in sql
        for sql, _params in updates
    )
    assert tracks[0]["musicbrainz_albumartistid"] == "existing-album-artist-id"
    assert tracks[0]["musicbrainz_artistid"] == "existing-album-artist-id"
    assert tracks[0].get("album_artist_mbid_checked_at")
    assert tracks[1]["musicbrainz_albumartistid"] == "existing-album-artist-id"


def test_resolve_metadata_writes_missing_artist_and_work_and_stamps_misses(monkeypatch):
    from services.popularity.stages import track_stage
    import api_clients.musicbrainz_http as mbhttp

    monkeypatch.setattr(mbhttp, "circuit_drop_count", lambda: 0)
    monkeypatch.setattr(mbhttp, "circuit_remaining_seconds", lambda: 0.0)
    monkeypatch.setattr(
        track_stage,
        "_album_recording_batch_keys",
        lambda **_k: ["batch-key"],
    )

    result = track_stage._resolve_track_mb_metadata(
        track_id="t1",
        track={
            "id": "t1",
            "title": "Song",
            "artist": "Artist",
            "recording_mbid": "rec-1",
            "genres": "Rock",
        },
        track_title="Song",
        track_artist="Artist",
        frozen_track=True,
        force_meta=True,
        options={
            "mb_batch_metadata": {
                "batch-key": {
                    "recording_mbid": "rec-1",
                    "artist_mbid": "artist-mbid",
                    "work_mbid": "work-mbid",
                }
            }
        },
    )
    payload = result["payload"]
    assert payload.get("musicbrainz_artistid") == "artist-mbid"
    assert payload.get("musicbrainz_workid") == "work-mbid"

    # Provider outage: a failed lookup is not stamped as a confirmed miss.
    class _EmptyMBService:
        def lookup_recording_metadata(self, *a, **k):
            return {}

    monkeypatch.setattr(track_stage, "get_shared_mb_service", lambda: _EmptyMBService())
    monkeypatch.setattr(track_stage, "_mb_remaining_seconds", lambda: 30.0)
    result2 = track_stage._resolve_track_mb_metadata(
        track_id="t2",
        track={
            "id": "t2",
            "title": "Song",
            "artist": "Artist",
            "recording_mbid": "rec-2",
            "genres": "Rock",
        },
        track_title="Song",
        track_artist="Artist",
        frozen_track=True,
        force_meta=True,
        options={"mb_batch_metadata": {}},
    )
    assert "artist_mbid_checked_at" not in result2["payload"]
    assert "work_mbid_checked_at" not in result2["payload"]


def test_scan_cleans_noncanonical_genres_and_preserves_user_manual(monkeypatch):
    from services.popularity.scan_stage_runner import _cleanup_album_genres_in_scan

    session = _FakeSession([])
    import db.engine as db_engine

    monkeypatch.setattr(db_engine, "db_session", lambda: session)
    tracks = [
        # "Cover" survives as a marker because the row carries the authoritative
        # ``is_cover`` flag — a provider genre string alone does not create one
        # (see genre_finalise: provider markers are evidence hints only).
        {"id": "t1", "genres": "alternative rock; catchy; Cover", "is_cover": True},
        {"id": "t2", "genres": "Rock; live", "genre_source": "user_manual"},
    ]
    changed = _cleanup_album_genres_in_scan(tracks, artist="Artist", album="Album")
    assert changed == 1
    assert tracks[0]["genres"] == "Alternative Rock, Cover"
    assert tracks[1]["genres"] == "Rock; live"
    assert any(
        "UPDATE tracks SET genres" in sql and params["id"] == "t1"
        for sql, params in session.calls
    )
